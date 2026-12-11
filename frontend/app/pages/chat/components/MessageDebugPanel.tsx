/**
 * MessageDebugPanel — right-side drawer showing request debug info (cost, tokens, pipeline).
 *
 * Only rendered when the user has `chat.debug:read` RBAC permission.
 * Fetches data by trace_id from the observability API. A request the gateway has
 * not stored yet is still running: its steps then come live (useLiveTrace), and
 * the stored request takes their place when it ends.
 */
import type React from "react";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";

import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import CircularProgress from "@mui/material/CircularProgress";
import Chip from "@mui/material/Chip";
import Drawer from "@mui/material/Drawer";
import IconButton from "@mui/material/IconButton";
import Stack from "@mui/material/Stack";
import Tab from "@mui/material/Tab";
import Tabs from "@mui/material/Tabs";
import Typography from "@mui/material/Typography";
import CloseIcon from "@mui/icons-material/Close";

import { ApiError } from "~/api/http";
import {
  observability,
  type RequestLog,
  type ToolCallLog,
} from "~/api/observability";
import RequestTrace from "~/components/trace/RequestTrace";
import TraceTimeline from "~/components/trace/TraceTimeline";
import { useLiveTrace, type LiveTrace } from "~/components/trace/useLiveTrace";
import { formatDuration } from "~/pages/admin/llm/calls/format";

const DRAWER_WIDTH = 420;
/** The gateway stores a request just after its trace ends: ask again this often, waiting twice as long each time. */
const STORE_TRIES = 4;
const STORE_FIRST_WAIT_MS = 400;

interface Props {
  traceId: string;
  open: boolean;
  onClose: () => void;
}

function fmtCost(v: number | string | null | undefined): string {
  if (v == null) return "—";
  return `$${Number(v).toFixed(6)}`;
}

function Detail({ label, value }: { label: string; value: string }) {
  return (
    <Box sx={{ minWidth: 100 }}>
      <Typography variant="caption" color="text.secondary">
        {label}
      </Typography>
      <Typography variant="body2" sx={{ wordBreak: "break-all" }}>
        {value}
      </Typography>
    </Box>
  );
}

function notStored(err: unknown): boolean {
  return err instanceof ApiError && err.status === 404;
}

export default function MessageDebugPanel({ traceId, open, onClose }: Props) {
  const { t } = useTranslation();
  const [request, setRequest] = useState<RequestLog | null>(null);
  const [toolCalls, setToolCalls] = useState<ToolCallLog[] | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [tab, setTab] = useState(0);
  // Not stored yet: the request is still running, so its steps come live.
  const [live, setLive] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [missing, setMissing] = useState(false);
  const liveTrace = useLiveTrace(traceId, open && live, attempt);

  useEffect(() => {
    if (!open || !traceId) return;

    let cancelled = false;
    setLoading(true);
    setError(null);
    setRequest(null);
    setToolCalls(null);
    setTab(0);
    setLive(false);
    setMissing(false);

    observability
      .requestByTrace(traceId)
      .then((data) => {
        if (!cancelled) setRequest(data);
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        if (notStored(err)) setLive(true);
        else
          setError(
            err instanceof Error ? err.message : t("common.load_failed"),
          );
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [open, traceId]);

  // The live trace ended: the stored request takes its place, once the gateway has stored it.
  const liveEnd = live && (liveTrace.state === "done" || liveTrace.state === "not_running") ? liveTrace.state : null;
  useEffect(() => {
    if (!open || !liveEnd) return;
    let cancelled = false;
    let timer: number | undefined;
    const load = (triesLeft: number, waitMs: number) => {
      observability
        .requestByTrace(traceId)
        .then((data) => {
          if (cancelled) return;
          setRequest(data);
          setLive(false);
        })
        .catch((err: unknown) => {
          if (cancelled) return;
          if (notStored(err) && triesLeft > 0) {
            timer = window.setTimeout(() => load(triesLeft - 1, waitMs * 2), waitMs);
          } else if (liveEnd === "not_running") {
            setMissing(true);
          }
          // A finished trace keeps its steps on view when the stored request cannot be loaded.
        });
    };
    load(STORE_TRIES, STORE_FIRST_WAIT_MS);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [open, liveEnd, traceId]);

  // Lazy-load tool calls when pipeline tab is first opened
  useEffect(() => {
    if (tab !== 1 || !request || toolCalls !== null) return;

    observability
      .toolCalls(request.request_id)
      .then(setToolCalls)
      .catch(() => setToolCalls([]));
  }, [tab, request, toolCalls]);

  return (
    <Drawer
      anchor="right"
      open={open}
      onClose={onClose}
      PaperProps={{ sx: { width: DRAWER_WIDTH, maxWidth: "90vw" } }}
    >
      {/* Header */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          px: 2,
          py: 1.5,
          borderBottom: 1,
          borderColor: "divider",
        }}
      >
        <Typography variant="subtitle1" fontWeight={600}>
          {t("chat.debug_panel_title", "Request Debug")}
        </Typography>
        <IconButton size="small" onClick={onClose} aria-label={t("common.close")}>
          <CloseIcon fontSize="small" />
        </IconButton>
      </Box>

      {/* Body */}
      {loading && (
        <Box sx={{ display: "flex", justifyContent: "center", py: 6 }}>
          <CircularProgress size={28} />
        </Box>
      )}

      {error && (
        <Box sx={{ px: 2, py: 4 }}>
          <Typography color="error" variant="body2">
            {error}
          </Typography>
        </Box>
      )}

      {!loading && !error && !request && live && (
        <LiveSteps
          trace={liveTrace}
          missing={missing}
          onRetry={() => setAttempt((n) => n + 1)}
        />
      )}

      {!loading && !error && request && (
        <>
          <Tabs
            value={tab}
            onChange={(_: React.SyntheticEvent, v: number) => setTab(v)}
            sx={{ px: 2, minHeight: 36 }}
            TabIndicatorProps={{ sx: { height: 2 } }}
          >
            <Tab
              label={t("observability.tab_details", "Details")}
              sx={{ minHeight: 36, textTransform: "none", fontSize: 13 }}
            />
            <Tab
              label={t("observability.tab_pipeline", "Pipeline")}
              sx={{ minHeight: 36, textTransform: "none", fontSize: 13 }}
            />
          </Tabs>

          {/* Details tab */}
          {tab === 0 && (
            <Box sx={{ p: 2, overflowY: "auto" }}>
              {/* Status chip */}
              <Box sx={{ mb: 2 }}>
                <Chip
                  label={`${request.status_code}`}
                  size="small"
                  color={
                    request.status_code >= 200 && request.status_code < 300
                      ? "success"
                      : request.status_code >= 400 && request.status_code < 500
                        ? "warning"
                        : "error"
                  }
                />
              </Box>

              <Stack spacing={1.5}>
                <Detail
                  label={t("observability.request_id", "Request ID")}
                  value={request.request_id}
                />
                <Detail
                  label={t("observability.trace_id", "Trace ID")}
                  value={request.trace_id ?? "—"}
                />
                <Detail
                  label={t("observability.provider", "Provider")}
                  value={request.provider_instance_id ?? "—"}
                />
                <Detail
                  label={t("observability.endpoint", "Endpoint")}
                  value={request.endpoint}
                />
                <Detail
                  label={t("observability.stream", "Stream")}
                  value={request.stream != null ? String(request.stream) : "—"}
                />

                {/* Latency */}
                <Detail
                  label={t("observability.col_latency", "Latency")}
                  value={`${request.latency_ms} ms`}
                />
                <Detail
                  label={t("observability.ttft", "TTFT")}
                  value={
                    request.ttft_ms != null ? `${request.ttft_ms} ms` : "—"
                  }
                />

                {/* Tokens */}
                <Detail
                  label={t("observability.prompt_tokens", "Prompt tokens")}
                  value={String(request.prompt_tokens ?? "—")}
                />
                <Detail
                  label={t(
                    "observability.completion_tokens",
                    "Completion tokens",
                  )}
                  value={String(request.completion_tokens ?? "—")}
                />
                <Detail
                  label={t("observability.cached_tokens", "Cached tokens")}
                  value={String(request.cached_tokens ?? "—")}
                />

                {/* Cost */}
                <Detail
                  label={t("observability.input_cost", "Input cost")}
                  value={fmtCost(request.estimated_input_cost)}
                />
                <Detail
                  label={t("observability.output_cost", "Output cost")}
                  value={fmtCost(request.estimated_output_cost)}
                />
                <Detail
                  label={t("observability.total_cost", "Total cost")}
                  value={fmtCost(request.estimated_total_cost)}
                />
                <Detail
                  label={t("observability.currency", "Currency")}
                  value={request.currency ?? "—"}
                />
                <Detail
                  label={t("observability.estimate_status", "Estimate status")}
                  value={request.cost_estimate_status ?? "—"}
                />

                {/* Misc */}
                <Detail
                  label={t("observability.session_id", "Session ID")}
                  value={request.session_id ?? "—"}
                />
                <Detail
                  label={t("observability.finish_reason", "Finish reason")}
                  value={request.finish_reason ?? "—"}
                />
                <Detail
                  label={t("observability.retry_count", "Retry count")}
                  value={String(request.retry_count ?? 0)}
                />
                <Detail
                  label={t("observability.mcp_tool_calls", "MCP tool calls")}
                  value={String(request.mcp_tool_call_count ?? 0)}
                />
                <Detail
                  label={t("observability.mcp_iterations", "MCP iterations")}
                  value={String(request.mcp_tool_loop_iterations ?? 0)}
                />

                {request.skills_used && request.skills_used.length > 0 && (
                  <Detail
                    label={t("observability.skills_used", "Skills used")}
                    value={request.skills_used.map((s) => s.name).join(", ")}
                  />
                )}
                {request.rag_context && (
                  <Detail
                    label={t("observability.rag_context", "RAG context")}
                    value={`${request.rag_context.chunk_count} chunks (top_k=${request.rag_context.top_k})`}
                  />
                )}
                {request.error_code && (
                  <Detail
                    label={t("observability.error", "Error")}
                    value={request.error_code}
                  />
                )}
              </Stack>
            </Box>
          )}

          {/* Pipeline tab */}
          {tab === 1 && (
            <Box sx={{ p: 2, overflowY: "auto" }}>
              {toolCalls === null ? (
                <Box sx={{ display: "flex", justifyContent: "center", py: 4 }}>
                  <CircularProgress size={24} />
                </Box>
              ) : (
                <RequestTrace request={request} toolCalls={toolCalls} />
              )}
            </Box>
          )}
        </>
      )}
    </Drawer>
  );
}

/** A running request's steps, live, and what the live view says about itself. */
function LiveSteps({ trace, missing, onRetry }: { trace: LiveTrace; missing: boolean; onRetry: () => void }) {
  const { t } = useTranslation();
  const { state, steps, elapsedMs } = trace;
  const retry = state === "too_slow" || state === "busy" || state === "unavailable";
  const message = missing
    ? t("observability.live.not_found")
    : state === "connecting"
      ? t("observability.live.waiting")
      : state === "done" || state === "not_running"
        ? t("observability.live.finished")
        : state === "live"
          ? null
          : t(`observability.live.${state}`);

  return (
    <Box sx={{ p: 2, overflowY: "auto" }}>
      <Box sx={{ display: "flex", alignItems: "center", flexWrap: "wrap", gap: 1, mb: 1.5 }}>
        <Chip label={t("observability.live.badge")} size="small" color="primary" variant="outlined" />
        {state === "live" && elapsedMs != null && (
          // Not announced: it changes four times a second.
          <Typography variant="body2" color="text.secondary" sx={{ fontVariantNumeric: "tabular-nums" }}>
            {t("observability.live.running_for", { value: formatDuration(elapsedMs) })}
          </Typography>
        )}
      </Box>
      <Typography role="status" variant="body2" color="text.secondary" sx={{ mb: message ? 1.5 : 0 }}>
        {message}
      </Typography>
      {retry && (
        <Button size="small" variant="outlined" onClick={onRetry} sx={{ mb: 1.5 }}>
          {t("observability.live.retry")}
        </Button>
      )}
      {steps.length > 0 && <TraceTimeline steps={steps} />}
    </Box>
  );
}
