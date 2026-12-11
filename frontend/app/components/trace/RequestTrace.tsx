/**
 * The trace of one stored gateway request: its steps, as far as its request row and
 * tool-call log record them, on the timeline.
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
  const steps = useMemo(() => stepsFromRequestLog(request, toolCalls), [request, toolCalls]);
  return <TraceTimeline steps={steps} />;
}
