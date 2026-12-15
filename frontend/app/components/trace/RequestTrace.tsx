/**
 * The trace of one stored gateway request on the timeline: the steps the gateway
 * recorded for it, or, for a row written before it recorded them, the steps its
 * request row and tool-call log prove.
 */
import { useMemo } from "react";

import type { RequestLog, ToolCallLog } from "~/api/observability";
import TraceTimeline from "./TraceTimeline";
import { stepsFromRequestLog } from "./traceSteps";

interface Props {
  request: RequestLog;
  toolCalls?: ToolCallLog[] | null;
}

export default function RequestTrace({ request, toolCalls }: Props) {
  const steps = useMemo(
    () => (request.steps?.length ? request.steps : stepsFromRequestLog(request, toolCalls)),
    [request, toolCalls],
  );
  return <TraceTimeline steps={steps} />;
}
