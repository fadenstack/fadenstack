/**
 * The steps of a running request, live, from the backend's live trace
 * (`/api/admin/observability/live/{trace_id}`, server-sent events).
 *
 * The stream is open while `enabled` and the page is visible. It closes when
 * the request ends, when the backend says it cannot go on, and while the tab
 * is hidden; a tab that shows again gets a fresh snapshot. A running step's bar
 * grows from the request's own clock (`elapsed_ms`), not the browser's.
 * Changing `attempt` opens it again after it stopped (a "Try again").
 */
import { useEffect, useMemo, useRef, useState } from "react";

import { observability, type TraceStep } from "~/api/observability";
import { mergeStep, withRunningTimes } from "./traceSteps";

export type LiveTraceState =
  /** Opened; nothing arrived yet. */
  | "connecting"
  /** Steps are arriving. */
  | "live"
  /** The request ended; the steps are the ones the gateway stored. */
  | "done"
  /** No step came: the request ended before, or runs nowhere. */
  | "not_running"
  /** The browser fell behind the request. */
  | "too_slow"
  /** Too many live views are open. */
  | "busy"
  /** The caller's sign-in or permission no longer holds. */
  | "ended"
  /** The backend refused the stream (no Redis there) or could not be reached. */
  | "unavailable";

/** The events after which the stream stays closed. */
const ENDS = ["not_running", "too_slow", "busy", "ended"] as const;
const TICK_MS = 250;

interface Live {
  steps: TraceStep[];
  /** The request's clock at the last event, in ms after it arrived. */
  elapsedMs: number | null;
  /** When that event came, on the browser's clock. */
  at: number;
  state: LiveTraceState;
}

const START: Live = { steps: [], elapsedMs: null, at: 0, state: "connecting" };

interface StepsData {
  elapsed_ms?: number;
  steps?: TraceStep[];
  step?: TraceStep;
}

function read(event: Event): StepsData | null {
  try {
    const data: unknown = JSON.parse((event as MessageEvent<string>).data);
    return data && typeof data === "object" ? (data as StepsData) : null;
  } catch {
    return null;
  }
}

function usePageVisible(): boolean {
  const [visible, setVisible] = useState(
    () => typeof document === "undefined" || document.visibilityState !== "hidden",
  );
  useEffect(() => {
    const onChange = () => setVisible(document.visibilityState !== "hidden");
    document.addEventListener("visibilitychange", onChange);
    return () => document.removeEventListener("visibilitychange", onChange);
  }, []);
  return visible;
}

export interface LiveTrace {
  steps: TraceStep[];
  state: LiveTraceState;
  /** How long the request has run, on its own clock; null before the first event. */
  elapsedMs: number | null;
}

export function useLiveTrace(traceId: string | null, enabled: boolean, attempt = 0): LiveTrace {
  const visible = usePageVisible();
  const [live, setLive] = useState<Live>(START);
  const [now, setNow] = useState(0);
  const stopped = useRef(false);

  useEffect(() => {
    stopped.current = false;
    setLive(START);
  }, [traceId, attempt]);

  useEffect(() => {
    if (!enabled || !traceId || !visible || stopped.current) return undefined;
    const source = new EventSource(observability.liveTraceUrl(traceId), { withCredentials: true });
    const stop = (patch: Partial<Live>) => {
      stopped.current = true;
      source.close();
      setLive((prev) => ({ ...prev, ...patch }));
    };
    source.addEventListener("snapshot", (event) => {
      const data = read(event);
      if (!data || !Array.isArray(data.steps)) return;
      const steps = data.steps;
      setLive({ steps, elapsedMs: data.elapsed_ms ?? null, at: performance.now(), state: "live" });
    });
    source.addEventListener("step", (event) => {
      const data = read(event);
      const step = data?.step;
      if (!data || !step) return;
      setLive((prev) => ({
        steps: mergeStep(prev.steps, step),
        elapsedMs: data.elapsed_ms ?? prev.elapsedMs,
        at: performance.now(),
        state: "live",
      }));
    });
    source.addEventListener("done", (event) => {
      const data = read(event);
      stop({
        ...(data && Array.isArray(data.steps) ? { steps: data.steps } : {}),
        ...(data?.elapsed_ms != null ? { elapsedMs: data.elapsed_ms } : {}),
        at: performance.now(),
        state: "done",
      });
    });
    for (const end of ENDS) source.addEventListener(end, () => stop({ state: end }));
    source.onerror = () => {
      // The browser tries again after a dropped connection, but not after a refusal (503, 403).
      if (!stopped.current && source.readyState === EventSource.CLOSED) stop({ state: "unavailable" });
    };
    return () => source.close();
  }, [traceId, enabled, visible, attempt]);

  const running = live.state === "live" && live.steps.some((s) => s.status === "running");
  useEffect(() => {
    if (!running) return undefined;
    setNow(performance.now());
    const timer = window.setInterval(() => setNow(performance.now()), TICK_MS);
    return () => window.clearInterval(timer);
  }, [running]);

  const elapsedMs = live.elapsedMs == null ? null : live.elapsedMs + (running ? Math.max(0, now - live.at) : 0);
  const steps = useMemo(
    () => (running && elapsedMs != null ? withRunningTimes(live.steps, elapsedMs) : live.steps),
    [live.steps, running, elapsedMs],
  );
  return { steps, state: live.state, elapsedMs };
}
