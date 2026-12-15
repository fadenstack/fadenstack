/**
 * The chat's debug panel on a request that still runs: the gateway has not
 * stored it, so its steps come live from the backend (useLiveTrace), and the
 * stored request takes their place when it ends.
 */
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "~/api/http";
import type { RequestLog, TraceStep } from "~/api/observability";

const api = vi.hoisted(() => ({ requestByTrace: vi.fn(), toolCalls: vi.fn() }));
vi.mock("~/api/observability", () => ({
  observability: {
    ...api,
    liveTraceUrl: (id: string) => `/api/admin/observability/live/${encodeURIComponent(id)}`,
  },
}));
const prefs = vi.hoisted(() => ({ get: vi.fn(), update: vi.fn() }));
vi.mock("~/api/preferences", () => ({ preferences: prefs }));

import MessageDebugPanel from "./MessageDebugPanel";
import { resetTraceShowSkippedCache } from "~/components/trace/useTraceShowSkipped";

class FakeEventSource {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSED = 2;
  static opened: FakeEventSource[] = [];
  readyState = FakeEventSource.CONNECTING;
  onerror: ((event: Event) => void) | null = null;
  private listeners = new Map<string, ((event: MessageEvent<string>) => void)[]>();

  constructor(
    readonly url: string,
    readonly init?: EventSourceInit,
  ) {
    FakeEventSource.opened.push(this);
  }

  addEventListener(type: string, listener: (event: MessageEvent<string>) => void) {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), listener]);
  }

  close() {
    this.readyState = FakeEventSource.CLOSED;
  }

  emit(type: string, data: unknown = {}) {
    act(() => {
      for (const listener of this.listeners.get(type) ?? []) {
        listener(new MessageEvent(type, { data: JSON.stringify(data) }));
      }
    });
  }

  /** The backend refused the stream (503 without Redis): the browser does not try again. */
  refuse() {
    act(() => {
      this.readyState = FakeEventSource.CLOSED;
      this.onerror?.(new Event("error"));
    });
  }
}

const notStored = () => new ApiError("API 404: Request not found for trace_id", 404);

const RUNNING: TraceStep[] = [
  { id: "request", kind: "request", status: "running", started_ms: 0, attrs: { stream: true } },
  { id: "s1", kind: "model.call", status: "running", parent_id: "request", started_ms: 20 },
];
const DONE: TraceStep[] = [
  { ...RUNNING[0], status: "ok", duration_ms: 640 },
  { ...RUNNING[1], status: "ok", duration_ms: 610, attrs: { tokens: 42 } },
];

const STORED = {
  request_id: "r-1",
  trace_id: "trace-1",
  status_code: 200,
  endpoint: "/v1/chat/completions",
  latency_ms: 640,
  steps: DONE,
} as unknown as RequestLog;

function latest(): FakeEventSource {
  const source = FakeEventSource.opened.at(-1);
  if (!source) throw new Error("no live stream opened");
  return source;
}

function setVisibility(state: DocumentVisibilityState) {
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => state });
  act(() => {
    document.dispatchEvent(new Event("visibilitychange"));
  });
}

describe("MessageDebugPanel on a running request", () => {
  beforeEach(() => {
    FakeEventSource.opened = [];
    vi.stubGlobal("EventSource", FakeEventSource);
    api.requestByTrace.mockReset();
    api.toolCalls.mockReset().mockResolvedValue([]);
    resetTraceShowSkippedCache();
    prefs.get.mockReset().mockResolvedValue({ preferences: {} });
    prefs.update.mockReset().mockResolvedValue({ preferences: {} });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    setVisibility("visible");
  });

  it("shows the steps live, then the stored request", async () => {
    api.requestByTrace.mockRejectedValueOnce(notStored()).mockResolvedValue(STORED);
    render(<MessageDebugPanel traceId="trace-1" open onClose={() => {}} />);

    await screen.findByText("Waiting for the request's steps…");
    const source = latest();
    expect(source.url).toBe("/api/admin/observability/live/trace-1");
    expect(source.init).toEqual({ withCredentials: true });

    source.emit("snapshot", { elapsed_ms: 120, steps: RUNNING });
    expect(screen.getByText("Live")).toBeInTheDocument();
    expect(screen.getByText("Model call")).toBeInTheDocument();
    expect(screen.getAllByText("Running")).toHaveLength(2);
    expect(screen.getByText(/^Running for /)).toBeInTheDocument();

    source.emit("step", { elapsed_ms: 630, step: DONE[1] });
    expect(screen.getAllByText("Running")).toHaveLength(1);
    expect(screen.getByText("42 tokens")).toBeInTheDocument();

    source.emit("done", { elapsed_ms: 640, steps: DONE });
    expect(source.readyState).toBe(FakeEventSource.CLOSED);
    await screen.findByRole("tab", { name: "Details" });
    expect(api.requestByTrace).toHaveBeenCalledTimes(2);
    expect(screen.queryByText("Live")).toBeNull();
  });

  it("opens no live stream for a request that is stored", async () => {
    api.requestByTrace.mockResolvedValue(STORED);
    render(<MessageDebugPanel traceId="trace-1" open onClose={() => {}} />);

    await screen.findByRole("tab", { name: "Details" });
    expect(FakeEventSource.opened).toEqual([]);
  });

  it("says when this server has no live view, and tries again on request", async () => {
    api.requestByTrace.mockRejectedValue(notStored());
    render(<MessageDebugPanel traceId="trace-1" open onClose={() => {}} />);
    await screen.findByText("Waiting for the request's steps…");

    latest().refuse();
    expect(screen.getByRole("status")).toHaveTextContent("The live view is not available on this server.");
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));

    expect(FakeEventSource.opened).toHaveLength(2);
    expect(screen.getByRole("status")).toHaveTextContent("Waiting for the request's steps…");
  });

  it.each([
    ["busy", "Too many live views are open. Close one, then try again.", true],
    ["too_slow", "The live view fell behind the request.", true],
    ["ended", "The live view stopped because your sign-in or permission could not be confirmed.", false],
  ])("ends on %s with what it means", async (event, text, again) => {
    api.requestByTrace.mockRejectedValue(notStored());
    render(<MessageDebugPanel traceId="trace-1" open onClose={() => {}} />);
    await screen.findByText("Waiting for the request's steps…");

    latest().emit(event);

    expect(latest().readyState).toBe(FakeEventSource.CLOSED);
    expect(screen.getByRole("status")).toHaveTextContent(text);
    expect(Boolean(screen.queryByRole("button", { name: "Try again" }))).toBe(again);
  });

  it("says so when the request runs nowhere and was never stored", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    api.requestByTrace.mockRejectedValue(notStored());
    render(<MessageDebugPanel traceId="trace-1" open onClose={() => {}} />);
    await screen.findByText("Waiting for the request's steps…");

    latest().emit("not_running");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(8000);
    });

    expect(screen.getByRole("status")).toHaveTextContent(
      "This request is not running, and no record of it was found.",
    );
    expect(api.requestByTrace).toHaveBeenCalledTimes(6);
  });

  it("closes the stream while the tab is hidden and gets a fresh snapshot when it shows", async () => {
    api.requestByTrace.mockRejectedValue(notStored());
    render(<MessageDebugPanel traceId="trace-1" open onClose={() => {}} />);
    await screen.findByText("Waiting for the request's steps…");
    const first = latest();
    first.emit("snapshot", { elapsed_ms: 120, steps: RUNNING });

    setVisibility("hidden");
    expect(first.readyState).toBe(FakeEventSource.CLOSED);
    expect(screen.getByText("Model call")).toBeInTheDocument();

    setVisibility("visible");
    await waitFor(() => expect(FakeEventSource.opened).toHaveLength(2));
  });
});
