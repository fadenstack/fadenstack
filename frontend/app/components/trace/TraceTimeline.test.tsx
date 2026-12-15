/**
 * The trace timeline: line icons and words, no emoji; any step kind shows;
 * skipped steps stay hidden until the person asks, and that choice is saved;
 * a bar is placed on the time axis only when the step's start was recorded.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const prefs = vi.hoisted(() => ({ get: vi.fn(), update: vi.fn() }));
vi.mock("~/api/preferences", () => ({ preferences: prefs }));

import TraceTimeline, { attrText } from "./TraceTimeline";
import type { TraceStep } from "./traceSteps";
import { resetTraceShowSkippedCache } from "./useTraceShowSkipped";

const steps: TraceStep[] = [
  { id: "request", kind: "request", status: "ok", started_ms: 0, duration_ms: 1000, attrs: { endpoint: "/v1/chat/completions" } },
  { id: "intent", kind: "intent.detect", status: "ok", parent_id: "request", started_ms: 10, duration_ms: 40 },
  { id: "skills", kind: "skills", status: "skipped", parent_id: "request", reason: "no_skill_used" },
  { id: "model", kind: "model.call", status: "ok", parent_id: "request", attrs: { ttft_ms: 300 } },
  { id: "loop", kind: "tools.loop", status: "ok", parent_id: "request", attrs: { calls: 1 } },
  {
    id: "call",
    kind: "tool.call",
    status: "error",
    parent_id: "loop",
    label: "get_weather",
    duration_ms: 120,
    reason: "timeout",
  },
];

describe("TraceTimeline", () => {
  beforeEach(() => {
    resetTraceShowSkippedCache();
    prefs.get.mockReset().mockResolvedValue({ preferences: {} });
    prefs.update.mockReset().mockResolvedValue({ preferences: {} });
  });

  it("names steps in words, with no emoji", () => {
    const { container } = render(<TraceTimeline steps={steps} />);
    expect(screen.getByText("Request")).toBeInTheDocument();
    expect(screen.getByText("Model call")).toBeInTheDocument();
    expect(screen.getByText("first token after 300 ms")).toBeInTheDocument();
    expect(container.textContent ?? "").not.toMatch(/\p{Extended_Pictographic}/u);
  });

  it("shows a kind it does not know, under a name made from the kind", () => {
    render(<TraceTimeline steps={steps} />);
    expect(screen.getByText("Intent detect")).toBeInTheDocument();
  });

  it("says why a step failed", () => {
    render(<TraceTimeline steps={steps} />);
    expect(screen.getByText("get_weather")).toBeInTheDocument();
    expect(screen.getByText(/Failed: timed out/)).toBeInTheDocument();
  });

  it("hides skipped steps until asked, and saves the choice", async () => {
    render(<TraceTimeline steps={steps} />);
    expect(screen.queryByText("Skills")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("switch", { name: "Show skipped steps (1)" }));
    expect(screen.getByText("Skills")).toBeInTheDocument();
    expect(screen.getByText(/Skipped: no skill used/)).toBeInTheDocument();
    await waitFor(() => expect(prefs.update).toHaveBeenCalledWith({ trace: { show_skipped: true } }));
  });

  it("starts with skipped steps shown when the person kept that", async () => {
    prefs.get.mockResolvedValue({ preferences: { trace: { show_skipped: true } } });
    render(<TraceTimeline steps={steps} />);
    expect(await screen.findByText("Skills")).toBeInTheDocument();
  });

  it("places bars only for recorded starts, outlines duration-only bars and says so", () => {
    render(<TraceTimeline steps={steps} />);
    expect(screen.getAllByTestId("trace-bar-placed")).toHaveLength(2); // request, intent
    expect(screen.getAllByTestId("trace-bar-duration")).toHaveLength(1); // the tool call
    expect(screen.getByText(/Outlined bars show how long a step took/)).toBeInTheDocument();
  });

  it("nests steps in lists, so a screen reader hears the structure", () => {
    render(<TraceTimeline steps={steps} />);
    const outer = screen.getByRole("list", { name: "Steps of this request" });
    expect(outer.querySelectorAll(":scope > li")).toHaveLength(1);
    expect(screen.getAllByRole("list").length).toBeGreaterThan(2);
  });

  it("says so when there are no steps", () => {
    render(<TraceTimeline steps={[]} />);
    expect(screen.getByText("No steps recorded for this request.")).toBeInTheDocument();
  });
});

describe("TraceTimeline, a streamed answer's check", () => {
  beforeEach(() => {
    resetTraceShowSkippedCache();
    prefs.get.mockReset().mockResolvedValue({ preferences: {} });
  });

  it("says the check ran during the stream when it has no time of its own", () => {
    render(
      <TraceTimeline
        steps={[
          { id: "request", kind: "request", status: "ok", started_ms: 0, duration_ms: 900, attrs: { stream: true } },
          { id: "guard", kind: "guard.output", status: "ok", parent_id: "request" },
        ]}
      />,
    );
    expect(screen.getByText("checked while the answer streamed")).toBeInTheDocument();
  });

  it("says nothing of the stream when the check was timed", () => {
    render(
      <TraceTimeline
        steps={[
          { id: "request", kind: "request", status: "ok", started_ms: 0, duration_ms: 900 },
          { id: "guard", kind: "guard.output", status: "ok", parent_id: "request", started_ms: 880, duration_ms: 15 },
        ]}
      />,
    );
    expect(screen.queryByText("checked while the answer streamed")).toBeNull();
  });
});

describe("attrText", () => {
  const t = ((key: string, options?: Record<string, unknown>) => `${key} ${JSON.stringify(options ?? {})}`) as never;

  it("words the counts the gateway records, and leaves out what it does not have", () => {
    for (const key of ["routes", "checks", "tools", "entities", "pictures_unchecked", "dropped"]) {
      expect(attrText(key, 2, t)).toBe(`observability.trace.attr.${key} {"count":2}`);
    }
    expect(attrText("entities", null, t)).toBeNull();
    expect(attrText("entities", "many", t)).toBeNull();
    expect(attrText("retries", 0, t)).toBeNull();
    expect(attrText("retries", 1, t)).toBe('observability.trace.attr.retries {"count":1}');
  });
});
