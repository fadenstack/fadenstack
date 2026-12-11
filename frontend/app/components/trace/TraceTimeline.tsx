/**
 * A request's steps as a timeline: one row per step, in the order they ran,
 * nested under the step they ran inside, each with a duration bar.
 *
 * A bar is placed on the request's time axis when the step's start was
 * recorded; when only its duration was, the bar is drawn as an outline from
 * the start of the axis, and a note says so. A step with no timing gets no bar.
 * Skipped steps are hidden unless the person switches them on; that choice is
 * kept in their preferences.
 */
import { useMemo } from "react";
import { useTranslation } from "react-i18next";
import type { TFunction } from "i18next";

import Box from "@mui/material/Box";
import FormControlLabel from "@mui/material/FormControlLabel";
import Switch from "@mui/material/Switch";
import Typography from "@mui/material/Typography";
import { alpha, useTheme } from "@mui/material/styles";
import ErrorOutlineOutlined from "@mui/icons-material/ErrorOutlineOutlined";

import { formatCount, formatDuration } from "~/pages/admin/llm/calls/format";
import {
  GENERIC_ICON,
  STEP_KINDS,
  buildTraceTree,
  countSkipped,
  kindFallbackLabel,
  traceTotalMs,
  type TraceAttrValue,
  type TraceNode,
  type TraceStep,
} from "./traceSteps";
import { useTraceShowSkipped } from "./useTraceShowSkipped";

const AXIS_TICKS = [0, 0.25, 0.5, 0.75, 1];
/** Room for the duration printed beside each bar, in px. */
const DURATION_WIDTH = 56;
/** Two columns (step, bar) when the trace itself is wide enough; the chat's drawer is not. */
const WIDE = "@container trace (min-width: 560px)";
const GRID_COLUMNS = { gridTemplateColumns: "1fr", [WIDE]: { gridTemplateColumns: "minmax(180px, 42%) 1fr" } };
const WIDE_ONLY = { display: "none", [WIDE]: { display: "block" } };

/** One attribute as a short phrase; null when there is nothing to say. */
export function attrText(key: string, value: TraceAttrValue, t: TFunction): string | null {
  if (value === null || value === undefined || value === "") return null;
  const n = typeof value === "number" ? value : Number.NaN;
  switch (key) {
    case "endpoint":
    case "model":
    case "provider":
    case "server":
    case "skills":
      return String(value);
    case "stream":
      return value === true ? t("observability.trace.attr.stream") : t("observability.trace.attr.whole");
    case "ttft_ms":
      return Number.isFinite(n) ? t("observability.trace.attr.ttft", { value: formatDuration(n) }) : null;
    case "tokens":
      return Number.isFinite(n) ? t("observability.trace.attr.tokens", { count: n, value: formatCount(n) }) : null;
    case "retries":
      // The gateway records 0 on every whole answer: only a retry is worth a line.
      return Number.isFinite(n) && n > 0 ? t("observability.trace.attr.retries", { count: n }) : null;
    case "calls":
      return Number.isFinite(n) ? t("observability.trace.attr.calls", { count: n }) : null;
    case "rounds":
      return Number.isFinite(n) ? t("observability.trace.attr.rounds", { count: n }) : null;
    case "round":
      return t("observability.trace.attr.round", { round: value });
    case "chunks":
      return Number.isFinite(n) ? t("observability.trace.attr.chunks", { count: n }) : null;
    case "routes":
      return Number.isFinite(n) ? t("observability.trace.attr.routes", { count: n }) : null;
    case "checks":
      return Number.isFinite(n) ? t("observability.trace.attr.checks", { count: n }) : null;
    case "tools":
      return Number.isFinite(n) ? t("observability.trace.attr.tools", { count: n }) : null;
    case "entities":
      return Number.isFinite(n) ? t("observability.trace.attr.entities", { count: n }) : null;
    case "pictures_unchecked":
      return Number.isFinite(n) ? t("observability.trace.attr.pictures_unchecked", { count: n }) : null;
    case "dropped":
      return Number.isFinite(n) ? t("observability.trace.attr.dropped", { count: n }) : null;
    case "status_code":
      return t("observability.trace.attr.status_code", { code: value });
    case "finish_reason":
      return t("observability.trace.attr.finish_reason", { reason: value });
    default:
      return typeof value === "boolean" ? `${key}: ${value ? "true" : "false"}` : `${key}: ${String(value)}`;
  }
}

/** The step's name: its own label (a tool's name), else its kind's. */
export function stepTitle(step: TraceStep, t: TFunction): string {
  if (step.label) return step.label;
  const known = STEP_KINDS[step.kind];
  return known ? t(known.labelKey) : kindFallbackLabel(step.kind);
}

/** Why a step failed or was skipped, in words where the console knows the code. */
function reasonText(reason: string, t: TFunction): string {
  return t(`observability.trace.reason.${reason}`, { defaultValue: reason });
}

interface Props {
  steps: TraceStep[];
}

export default function TraceTimeline({ steps }: Props) {
  const { t } = useTranslation();
  const [showSkipped, setShowSkipped] = useTraceShowSkipped();
  const tree = useMemo(() => buildTraceTree(steps, showSkipped), [steps, showSkipped]);
  const total = useMemo(() => traceTotalMs(steps), [steps]);
  const skipped = countSkipped(steps);
  const outlineShown = useMemo(
    () => steps.some((s) => s.duration_ms != null && s.started_ms == null && (showSkipped || s.status !== "skipped")),
    [steps, showSkipped],
  );

  if (steps.length === 0) {
    return (
      <Typography variant="body2" color="text.secondary">
        {t("observability.trace.empty")}
      </Typography>
    );
  }

  return (
    <Box sx={{ containerType: "inline-size", containerName: "trace" }}>
      <Box
        aria-hidden
        sx={{ display: "grid", ...GRID_COLUMNS, columnGap: 1.5, mb: 0.5 }}
      >
        <Box sx={WIDE_ONLY} />
        <Box sx={{ display: "flex", gap: 1 }}>
          <Box sx={{ position: "relative", flex: 1, height: 16 }}>
          {AXIS_TICKS.map((tick) => (
            <Typography
              key={tick}
              variant="caption"
              color="text.secondary"
              sx={{
                position: "absolute",
                insetInlineStart: `${tick * 100}%`,
                transform: tick === 0 ? "none" : tick === 1 ? "translateX(-100%)" : "translateX(-50%)",
                fontSize: "0.68rem",
                fontVariantNumeric: "tabular-nums",
                whiteSpace: "nowrap",
              }}
            >
              {formatDuration(total * tick)}
            </Typography>
          ))}
          </Box>
          {/* the width of the duration beside each bar, so ticks line up with the bars */}
          <Box sx={{ minWidth: DURATION_WIDTH }} />
        </Box>
      </Box>

      <StepList nodes={tree} total={total} label={t("observability.trace.list_label")} />

      {(skipped > 0 || outlineShown) && (
        <Box sx={{ mt: 1, display: "flex", flexWrap: "wrap", alignItems: "center", columnGap: 2, rowGap: 0.5 }}>
          {skipped > 0 && (
            <FormControlLabel
              control={
                <Switch size="small" checked={showSkipped} onChange={(e) => setShowSkipped(e.target.checked)} />
              }
              label={<Typography variant="body2">{t("observability.trace.show_skipped", { count: skipped })}</Typography>}
            />
          )}
          {outlineShown && (
            <Typography variant="caption" color="text.secondary">
              {t("observability.trace.note_duration_only")}
            </Typography>
          )}
        </Box>
      )}
    </Box>
  );
}

function StepList({ nodes, total, label }: { nodes: TraceNode[]; total: number; label?: string }) {
  return (
    <Box component="ol" aria-label={label} sx={{ listStyle: "none", m: 0, p: 0 }}>
      {nodes.map((node) => (
        <StepRow key={node.step.id} node={node} total={total} />
      ))}
    </Box>
  );
}

function StepRow({ node, total }: { node: TraceNode; total: number }) {
  const { t } = useTranslation();
  const theme = useTheme();
  const { step, depth, children } = node;
  const known = STEP_KINDS[step.kind];
  const Icon = known?.icon ?? GENERIC_ICON;
  const errored = step.status === "error";
  const skipped = step.status === "skipped";
  const details = Object.entries(step.attrs ?? {})
    .map(([key, value]) => attrText(key, value, t))
    .filter((text): text is string => Boolean(text));
  if (step.kind === "guard.output" && step.duration_ms == null && !skipped) {
    // A streamed answer is checked on the stream itself, so its check has no time of its own
    // (gateway services/gateway/service.py, _end_stream_steps); a whole answer's check is timed.
    details.push(t("observability.trace.during_stream"));
  }
  const statusText =
    step.status === "error"
      ? t("observability.trace.status.error")
      : step.status === "skipped"
        ? t("observability.trace.status.skipped")
        : step.status === "running"
          ? t("observability.trace.status.running")
          : null;
  const reason = step.reason ? reasonText(step.reason, t) : null;

  return (
    <Box component="li">
      <Box
        sx={{
          display: "grid",
          ...GRID_COLUMNS,
          columnGap: 1.5,
          rowGap: 0.25,
          alignItems: "center",
          py: 0.5,
          borderBottom: 1,
          borderColor: "divider",
        }}
      >
        <Box sx={{ display: "flex", alignItems: "flex-start", gap: 1, minWidth: 0, paddingInlineStart: (th) => th.spacing(depth * 2.5) }}>
          <Icon
            aria-hidden
            fontSize="small"
            sx={{ mt: "2px", color: errored ? "error.main" : skipped ? "text.disabled" : "text.secondary" }}
          />
          <Box sx={{ minWidth: 0 }}>
            <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "baseline", columnGap: 1 }}>
              <Typography
                variant="body2"
                component="span"
                sx={{
                  fontWeight: depth === 0 ? 600 : 500,
                  color: skipped ? "text.secondary" : errored ? "error.main" : "text.primary",
                  overflowWrap: "break-word",
                }}
              >
                {stepTitle(step, t)}
              </Typography>
              {statusText && (
                <Typography variant="caption" component="span" sx={{ color: errored ? "error.main" : "text.secondary" }}>
                  {errored && (
                    <ErrorOutlineOutlined
                      aria-hidden
                      sx={{ fontSize: 14, verticalAlign: "text-bottom", marginInlineEnd: (th) => th.spacing(0.25) }}
                    />
                  )}
                  {statusText}
                  {reason ? `: ${reason}` : ""}
                </Typography>
              )}
            </Box>
            {details.length > 0 && (
              <Typography variant="caption" color="text.secondary" component="div" sx={{ overflowWrap: "break-word" }}>
                {details.join(" · ")}
              </Typography>
            )}
          </Box>
        </Box>
        <StepBar step={step} total={total} color={errored ? theme.palette.error.main : theme.palette.primary.main} />
      </Box>
      {children.length > 0 && <StepList nodes={children} total={total} />}
    </Box>
  );
}

function StepBar({ step, total, color }: { step: TraceStep; total: number; color: string }) {
  if (step.duration_ms == null || !Number.isFinite(step.duration_ms) || step.status === "skipped") {
    return <Box sx={WIDE_ONLY} />;
  }
  const placed = step.started_ms != null && Number.isFinite(step.started_ms);
  const start = placed ? Math.min(100, Math.max(0, ((step.started_ms as number) / total) * 100)) : 0;
  const width = Math.max(0.6, Math.min(100 - start, (step.duration_ms / total) * 100));
  // A running step's bar (live trace, withRunningTimes) is lighter: it still grows.
  const fill = step.status === "running" ? 0.45 : 0.85;
  return (
    <Box sx={{ display: "flex", alignItems: "center", gap: 1, minWidth: 0 }}>
      <Box aria-hidden sx={{ position: "relative", flex: 1, height: 18, borderRadius: 0.5, bgcolor: "action.hover" }}>
        <Box
          data-testid={placed ? "trace-bar-placed" : "trace-bar-duration"}
          sx={{
            position: "absolute",
            insetInlineStart: `${start}%`,
            width: `${width}%`,
            top: 3,
            bottom: 3,
            borderRadius: 0.25,
            ...(placed
              ? { bgcolor: alpha(color, fill) }
              : { border: 1.5, borderColor: alpha(color, 0.85), bgcolor: alpha(color, 0.12) }),
          }}
        />
      </Box>
      <Typography
        variant="caption"
        sx={{ minWidth: DURATION_WIDTH, textAlign: "end", fontVariantNumeric: "tabular-nums", whiteSpace: "nowrap" }}
      >
        {formatDuration(step.duration_ms)}
      </Typography>
    </Box>
  );
}
