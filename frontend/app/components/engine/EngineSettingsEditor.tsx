/**
 * Engine settings, in the words of what they do.
 *
 * Replaces a panel that listed vLLM's command-line flags by name, with
 * defaults of its own invention (tool calling "on", parser "openai") and a
 * version filter pinned to vLLM 0.7.3. Here the choices an operator actually
 * makes come first, each in plain language with what it costs: how long a
 * conversation can be, how much of the card to use, how many requests at
 * once, whether the model calls tools or thinks aloud. Every other vLLM flag
 * is still reachable, searchable, with vLLM's own description -- and the
 * exact command that will run is always one click away.
 *
 * Controlled: the parent owns `value` (vLLM argument names, snake_case) and
 * `extra` (flags typed as text). Only settings that were chosen are in
 * `value`; anything absent is the engine's default. The same editor serves a
 * cluster deployment and a legacy container runtime: the adapters in
 * `~/lib/engine` store it either way.
 */
import { useEffect, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";

import Accordion from "@mui/material/Accordion";
import AccordionDetails from "@mui/material/AccordionDetails";
import AccordionSummary from "@mui/material/AccordionSummary";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Card from "@mui/material/Card";
import CardContent from "@mui/material/CardContent";
import Chip from "@mui/material/Chip";
import FormControlLabel from "@mui/material/FormControlLabel";
import Grid from "@mui/material/Grid";
import IconButton from "@mui/material/IconButton";
import InputAdornment from "@mui/material/InputAdornment";
import MenuItem from "@mui/material/MenuItem";
import Slider from "@mui/material/Slider";
import Stack from "@mui/material/Stack";
import Switch from "@mui/material/Switch";
import TextField from "@mui/material/TextField";
import ToggleButton from "@mui/material/ToggleButton";
import ToggleButtonGroup from "@mui/material/ToggleButtonGroup";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";

import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import LockOutlinedIcon from "@mui/icons-material/LockOutlined";
import RestartAltIcon from "@mui/icons-material/RestartAlt";
import SearchIcon from "@mui/icons-material/Search";

import { auth } from "~/api/auth";
import type { MetalPolicy } from "~/api/marketplace";
import {
  CATALOG,
  PRESETS,
  applyPreset,
  checkSettings,
  commandLine,
  formatBytes,
  formatTokens,
  jsonProblem,
  type EngineConfig,
  type EngineTarget,
  type EngineValue,
  type EngineWarning,
  type FlagDef,
  type HardwareFacts,
  type ModelFacts,
  isSuperuserOnly,
  presetChanges,
  type PresetId,
} from "~/lib/engine";

export interface EngineSuggestion {
  config: EngineConfig;
  /** Why each suggested value was chosen (a code the interface words). */
  reasons: Record<string, string>;
}

/** The Mac the settings are for: what it allows and the memory its share is a fraction of. */
export interface MacEngineView {
  policy: MetalPolicy;
  /** R, Metal's recommended working set: the share is a fraction of this, not of the whole memory. */
  workingSetBytes?: number | null;
  /** The Mac runtime's version (vLLM-Metal). */
  runtimeVersion?: string | null;
}

export interface EngineSettingsEditorProps {
  value: EngineConfig;
  extra?: string;
  onChange: (value: EngineConfig, extra: string) => void;
  target: EngineTarget;
  model?: ModelFacts;
  hardware?: HardwareFacts;
  suggested?: EngineSuggestion;
  disabled?: boolean;
  /** Whether the user may set what only a superuser may; looked up when not given. */
  isSuperuser?: boolean;
  /** Set when the target is a Mac: the form offers only what vLLM-Metal can run. */
  mac?: MacEngineView;
  /**
   * The share the server writes when none is set, beside its own host
   * (``machine_caps.fill_default_share``), in place of the engine's default.
   */
  filledShare?: number | null;
}

/** The memory share a cluster uses when none is chosen (the compiler's default). */
const CLUSTER_DEFAULT_SHARE = 0.8;
/** vLLM's own default. */
const ENGINE_DEFAULT_SHARE = 0.92;

const CONTEXT_STEPS = [2048, 4096, 8192, 16384, 32768, 65536, 131072, 262144, 524288, 1048576];
const SEQ_STEPS = [8, 16, 32, 64, 128, 256, 512];

type Tri = "auto" | "on" | "off";

function tri(value: EngineValue | undefined): Tri {
  if (value === true) return "on";
  if (value === false) return "off";
  return "auto";
}

export function EngineSettingsEditor({
  value,
  extra = "",
  onChange,
  target,
  model,
  hardware,
  suggested,
  disabled = false,
  isSuperuser,
  mac,
  filledShare,
}: EngineSettingsEditorProps) {
  const { t } = useTranslation();
  // Unknown counts as not a superuser: the setting stays locked until the answer is in.
  const [fetchedSuperuser, setFetchedSuperuser] = useState(false);
  useEffect(() => {
    if (isSuperuser !== undefined) return;
    let live = true;
    auth.me().then(
      (u) => live && setFetchedSuperuser(u.is_superuser),
      () => undefined,
    );
    return () => {
      live = false;
    };
  }, [isSuperuser]);
  const superuser = isSuperuser ?? fetchedSuperuser;
  const locked = (key: string) => !superuser && isSuperuserOnly(key);
  const [preset, setPreset] = useState<PresetId | null>(null);
  const [search, setSearch] = useState("");
  const [onlyChanged, setOnlyChanged] = useState(true);
  const [copied, setCopied] = useState(false);

  const warnings = useMemo(() => checkSettings(value, extra, model, hardware), [value, extra, model, hardware]);
  const reasons = suggested?.reasons ?? {};
  const isEmbedding = (model?.capabilities ?? []).includes("embedding");
  const tp = Math.max(1, hardware?.tensorParallel ?? 1);
  // On a Mac the backend's policy is the only list: a setting it does not allow is shown off, with why.
  const macAllowed = mac ? new Set(mac.policy.allowed_keys) : null;
  const macRefuses = (key: string) => Boolean(macAllowed && (!macAllowed.has(key) || key in mac!.policy.forced));
  const macNote = (key: string) => (macRefuses(key) ? t(`engine.mac.${key}`) : undefined);
  const toolParsers = mac ? CATALOG.toolParsers.filter((p) => mac.policy.tool_parsers.includes(p)) : CATALOG.toolParsers;
  const reasoningParsers = mac
    ? CATALOG.reasoningParsers.filter((p) => mac.policy.reasoning_parsers.includes(p))
    : CATALOG.reasoningParsers;
  /** The setting a preset needs that a Mac refuses, if any. */
  function presetRefusedBy(id: PresetId): string | null {
    if (!mac) return null;
    for (const [key, v] of Object.entries(presetChanges(id, model, hardware))) {
      if (!macAllowed!.has(key)) return key;
      if (key in mac.policy.forced && v !== mac.policy.forced[key]) return key;
    }
    return null;
  }

  function set(key: string, next: EngineValue | undefined) {
    const copy = { ...value };
    if (next === undefined || next === "") delete copy[key];
    else copy[key] = next;
    setPreset(null);
    onChange(copy, extra);
  }

  function setMany(changes: Record<string, EngineValue | undefined>) {
    const copy = { ...value };
    for (const [key, next] of Object.entries(changes)) {
      if (next === undefined) delete copy[key];
      else copy[key] = next;
    }
    setPreset(null);
    onChange(copy, extra);
  }

  function choosePreset(next: PresetId | null) {
    if (!next) return;
    setPreset(next);
    onChange(applyPreset(value, next, suggested?.config ?? {}, model, hardware), extra);
  }

  // ── context ──
  const trained = model?.maxContext ?? null;
  const fitsMax = hardware?.maxContextThatFits ?? null;
  const contextChoices = useMemo(() => {
    const cap = trained ?? 1048576;
    const steps = CONTEXT_STEPS.filter((s) => s <= cap);
    if (trained && !steps.includes(trained)) steps.push(trained);
    const current = Number(value.max_model_len);
    if (Number.isFinite(current) && current > 0 && !steps.includes(current)) steps.push(current);
    return steps.sort((a, b) => a - b);
  }, [trained, value.max_model_len]);
  const context = Number(value.max_model_len) || null;
  const kvPerConversation =
    model?.kvBytesPerToken && (context ?? trained)
      ? (model.kvBytesPerToken * ((context ?? trained) as number) * (value.kv_cache_dtype === "fp8" ? 0.5 : 1)) / tp
      : null;

  // ── memory share ──
  const defaultShare = filledShare ?? (target === "cluster" ? CLUSTER_DEFAULT_SHARE : ENGINE_DEFAULT_SHARE);
  const share = Number(value.gpu_memory_utilization) || defaultShare;
  // On a Mac the share is a fraction of the working set R, not of the whole memory.
  const shareBase = mac ? (mac.workingSetBytes ?? null) : (hardware?.gpuBytes ?? null);
  const shareBytes = shareBase ? shareBase * share : null;

  // ── tools / reasoning ──
  const toolsOn = value.enable_auto_tool_choice === true && Boolean(value.tool_call_parser);
  const suggestedTool = typeof suggested?.config.tool_call_parser === "string" ? suggested.config.tool_call_parser : null;
  const suggestedReasoning =
    typeof suggested?.config.reasoning_parser === "string" ? suggested.config.reasoning_parser : null;

  function suggestionChip(key: string) {
    const code = reasons[key];
    if (!code || suggested?.config[key] === undefined) return null;
    const same = JSON.stringify(suggested.config[key]) === JSON.stringify(value[key]);
    return (
      <Tooltip title={t(`engine.reason.${code}`, { defaultValue: "" })}>
        <Chip
          size="small"
          variant="outlined"
          color={same ? "success" : "default"}
          label={same ? t("engine.suggested") : t("engine.suggested_value", { value: String(suggested.config[key]) })}
          onClick={same || disabled ? undefined : () => set(key, suggested.config[key])}
          sx={{ height: 20, fontSize: "0.7rem" }}
        />
      </Tooltip>
    );
  }

  const changedCount = Object.keys(value).length + (extra.trim() ? 1 : 0);
  const modelName = model?.repoId ?? "";
  const preview = commandLine(modelName, value) + (extra.trim() ? ` ${extra.trim()}` : "");

  return (
    <Stack spacing={2} data-testid="engine-settings">
      {/* ── Presets ─────────────────────────────────────────────── */}
      <Stack direction={{ xs: "column", md: "row" }} spacing={1} alignItems={{ md: "center" }}>
        <Typography variant="body2" color="text.secondary" sx={{ minWidth: 90 }}>
          {t("engine.preset_label")}
        </Typography>
        <ToggleButtonGroup
          exclusive
          size="small"
          value={preset}
          disabled={disabled}
          onChange={(_, next: PresetId | null) => choosePreset(next)}
          sx={{ flexWrap: "wrap" }}
        >
          {PRESETS.map((id) => {
            const refusedBy = presetRefusedBy(id);
            return (
              <Tooltip
                key={id}
                title={refusedBy ? t("engine.mac.preset", { setting: refusedBy }) : t(`engine.preset.${id}_help`)}
              >
                <span>
                  <ToggleButton
                    value={id}
                    disabled={refusedBy !== null}
                    data-testid={`engine-preset-${id}`}
                    sx={{ textTransform: "none" }}
                  >
                    {t(`engine.preset.${id}`)}
                  </ToggleButton>
                </span>
              </Tooltip>
            );
          })}
        </ToggleButtonGroup>
        <Box sx={{ flexGrow: 1 }} />
        <Chip
          size="small"
          variant="outlined"
          label={t("engine.changed_count", { count: changedCount })}
        />
        {suggested && (
          <Tooltip title={t("engine.reset_suggested_help")}>
            <span>
              <Button
                size="small"
                startIcon={<RestartAltIcon />}
                disabled={disabled}
                onClick={() => {
                  setPreset(null);
                  onChange({ ...suggested.config }, "");
                }}
              >
                {t("engine.reset_suggested")}
              </Button>
            </span>
          </Tooltip>
        )}
      </Stack>

      {warnings.length > 0 && (
        <Stack spacing={1}>
          {warnings.map((w) => (
            <Alert
              key={w.code}
              severity={w.code === "remote_code" || w.code === "extra_invalid" ? "warning" : "info"}
              data-testid={`engine-warning-${w.code}`}
            >
              {warningText(t, w)}
            </Alert>
          ))}
        </Stack>
      )}

      <Grid container spacing={2}>
        {/* ── Context and memory ─────────────────────────────────── */}
        <Grid size={{ xs: 12, md: 6 }}>
          <Section title={t("engine.section.memory")}>
            <Row
              label={t("engine.context.label")}
              chip={suggestionChip("max_model_len")}
              help={
                context
                  ? t("engine.context.help_set", {
                      tokens: formatTokens(context),
                      words: Math.round((context * 0.75) / 100) * 100,
                    })
                  : trained
                    ? t("engine.context.help_auto", { tokens: formatTokens(trained) })
                    : t("engine.context.help_unknown")
              }
            >
              <TextField
                select
                size="small"
                fullWidth
                disabled={disabled}
                value={context ?? ""}
                onChange={(e) => set("max_model_len", e.target.value === "" ? undefined : Number(e.target.value))}
                slotProps={{ select: { displayEmpty: true }, htmlInput: { "data-testid": "engine-context" } }}
              >
                <MenuItem value="">
                  {trained ? t("engine.context.auto_known", { tokens: formatTokens(trained) }) : t("engine.auto")}
                </MenuItem>
                {contextChoices.map((c) => (
                  <MenuItem key={c} value={c}>
                    {formatTokens(c)} {t("engine.context.tokens")}
                    {c === trained ? ` · ${t("engine.context.model_max")}` : ""}
                    {fitsMax && c > fitsMax ? ` · ${t("engine.context.over_memory")}` : ""}
                  </MenuItem>
                ))}
              </TextField>
              {kvPerConversation !== null && (
                <Typography variant="caption" color="text.secondary">
                  {t("engine.context.cache_cost", { size: formatBytes(kvPerConversation) })}
                </Typography>
              )}
            </Row>

            <Row
              label={t("engine.memory.label")}
              chip={suggestionChip("gpu_memory_utilization")}
              help={
                shareBytes
                  ? t(mac ? "engine.memory.help_mac" : "engine.memory.help_bytes", {
                      size: formatBytes(shareBytes),
                      total: formatBytes(shareBase),
                    })
                  : t("engine.memory.help")
              }
            >
              <Stack direction="row" spacing={2} alignItems="center">
                <Slider
                  size="small"
                  min={0.05}
                  max={0.95}
                  step={mac ? 0.01 : 0.05}
                  disabled={disabled}
                  value={share}
                  valueLabelDisplay="auto"
                  valueLabelFormat={(v) => `${Math.round(v * 100)}%`}
                  onChange={(_, v) => set("gpu_memory_utilization", Math.round((v as number) * 100) / 100)}
                  aria-label={t("engine.memory.label")}
                  data-testid="engine-memory"
                />
                <Typography variant="body2" sx={{ minWidth: 44, textAlign: "right" }}>
                  {Math.round(share * 100)}%
                </Typography>
              </Stack>
              {value.gpu_memory_utilization === undefined && (
                <Typography variant="caption" color="text.secondary">
                  {t(filledShare != null ? "engine.memory.default_server" : "engine.memory.default", {
                    pct: Math.round(defaultShare * 100),
                  })}
                </Typography>
              )}
            </Row>

            <Row
              label={t("engine.kv8.label")}
              chip={suggestionChip("kv_cache_dtype")}
              help={t("engine.kv8.help")}
              refused={macNote("kv_cache_dtype")}
            >
              <Switch
                disabled={disabled || macRefuses("kv_cache_dtype")}
                checked={value.kv_cache_dtype === "fp8"}
                onChange={(_, on) => set("kv_cache_dtype", on ? "fp8" : undefined)}
                slotProps={{ input: { "aria-label": t("engine.kv8.label") } }}
              />
            </Row>
          </Section>
        </Grid>

        {/* ── Throughput ─────────────────────────────────────────── */}
        <Grid size={{ xs: 12, md: 6 }}>
          <Section title={t("engine.section.throughput")}>
            <Row
              label={t("engine.seqs.label")}
              chip={suggestionChip("max_num_seqs")}
              help={t("engine.seqs.help")}
            >
              <TextField
                select
                size="small"
                fullWidth
                disabled={disabled}
                value={value.max_num_seqs ?? ""}
                onChange={(e) => set("max_num_seqs", e.target.value === "" ? undefined : Number(e.target.value))}
                slotProps={{ select: { displayEmpty: true } }}
              >
                <MenuItem value="">{t("engine.auto")}</MenuItem>
                {[...new Set([...SEQ_STEPS, ...(typeof value.max_num_seqs === "number" ? [value.max_num_seqs] : [])])]
                  .sort((a, b) => a - b)
                  .map((n) => (
                    <MenuItem key={n} value={n}>
                      {n}
                    </MenuItem>
                  ))}
              </TextField>
            </Row>
            <TriRow
              label={t("engine.prefix.label")}
              help={t("engine.prefix.help")}
              value={macRefuses("enable_prefix_caching") ? "off" : tri(value.enable_prefix_caching)}
              disabled={disabled}
              onChange={(v) => set("enable_prefix_caching", v === "auto" ? undefined : v === "on")}
              chip={suggestionChip("enable_prefix_caching")}
              refused={macNote("enable_prefix_caching")}
              disabledValues={macRefuses("enable_prefix_caching") ? ["auto", "on"] : undefined}
            />
            <TriRow
              label={t("engine.chunked.label")}
              help={t("engine.chunked.help")}
              value={tri(value.enable_chunked_prefill)}
              disabled={disabled}
              onChange={(v) => set("enable_chunked_prefill", v === "auto" ? undefined : v === "on")}
              chip={suggestionChip("enable_chunked_prefill")}
              refused={macNote("enable_chunked_prefill")}
              disabledValues={macRefuses("enable_chunked_prefill") ? ["auto", "on", "off"] : undefined}
            />
          </Section>
        </Grid>

        {/* ── What it can do ─────────────────────────────────────── */}
        <Grid size={{ xs: 12, md: 6 }}>
          <Section title={t("engine.section.abilities")}>
            {isEmbedding ? (
              <Row
                label={t("engine.embed.label")}
                chip={suggestionChip("runner")}
                help={t("engine.embed.help")}
              >
                <Switch
                  disabled={disabled}
                  checked={value.runner === "pooling"}
                  onChange={(_, on) =>
                    setMany(
                      on
                        ? { runner: "pooling", ...(suggested?.config.convert ? { convert: suggested.config.convert } : {}) }
                        : { runner: undefined, convert: undefined },
                    )
                  }
                  slotProps={{ input: { "aria-label": t("engine.embed.label") } }}
                />
              </Row>
            ) : (
              <>
                <Row
                  label={t("engine.tools.label")}
                  chip={suggestionChip("tool_call_parser")}
                  help={toolsOn ? t("engine.tools.help_on") : t("engine.tools.help_off")}
                >
                  <Stack direction="row" spacing={1} alignItems="center">
                    <Switch
                      disabled={disabled}
                      checked={toolsOn}
                      onChange={(_, on) =>
                        setMany(
                          on
                            ? {
                                enable_auto_tool_choice: true,
                                tool_call_parser:
                                  (typeof value.tool_call_parser === "string" && value.tool_call_parser) ||
                                  suggestedTool ||
                                  "hermes",
                              }
                            : { enable_auto_tool_choice: undefined, tool_call_parser: undefined },
                        )
                      }
                      slotProps={{ input: { "aria-label": t("engine.tools.label") } }}
                    />
                    {toolsOn && (
                      <TextField
                        select
                        size="small"
                        fullWidth
                        disabled={disabled}
                        label={t("engine.tools.parser")}
                        value={String(value.tool_call_parser)}
                        onChange={(e) => set("tool_call_parser", e.target.value)}
                        slotProps={{ htmlInput: { "data-testid": "engine-tool-parser" } }}
                      >
                        {toolParsers.map((p) => (
                          <MenuItem key={p} value={p}>
                            {p}
                            {p === suggestedTool ? ` · ${t("engine.suggested")}` : ""}
                          </MenuItem>
                        ))}
                      </TextField>
                    )}
                  </Stack>
                </Row>
                <Row
                  label={t("engine.reasoning.label")}
                  chip={suggestionChip("reasoning_parser")}
                  help={t("engine.reasoning.help")}
                  note={mac ? t("engine.mac.parsers") : undefined}
                >
                  <TextField
                    select
                    size="small"
                    fullWidth
                    disabled={disabled}
                    value={typeof value.reasoning_parser === "string" ? value.reasoning_parser : ""}
                    onChange={(e) => set("reasoning_parser", e.target.value || undefined)}
                    slotProps={{ select: { displayEmpty: true }, htmlInput: { "data-testid": "engine-reasoning" } }}
                  >
                    <MenuItem value="">{t("engine.reasoning.off")}</MenuItem>
                    {reasoningParsers.map((p) => (
                      <MenuItem key={p} value={p}>
                        {p}
                        {p === suggestedReasoning ? ` · ${t("engine.suggested")}` : ""}
                      </MenuItem>
                    ))}
                  </TextField>
                </Row>
              </>
            )}
          </Section>
        </Grid>

        {/* ── Compatibility ──────────────────────────────────────── */}
        <Grid size={{ xs: 12, md: 6 }}>
          <Section title={t("engine.section.compatibility")}>
            <Row
              label={t("engine.eager.label")}
              chip={suggestionChip("enforce_eager")}
              help={t("engine.eager.help")}
              refused={macNote("enforce_eager")}
            >
              <Switch
                disabled={disabled || macRefuses("enforce_eager")}
                checked={value.enforce_eager === true}
                onChange={(_, on) => set("enforce_eager", on ? true : undefined)}
                slotProps={{ input: { "aria-label": t("engine.eager.label") } }}
              />
            </Row>
            <Row
              label={t("engine.remote.label")}
              help={model?.needsRemoteCode ? t("engine.remote.help_needed") : t("engine.remote.help")}
              refused={macNote("trust_remote_code")}
              note={!macNote("trust_remote_code") && locked("trust_remote_code") ? t("engine.admin_only") : undefined}
            >
              <Switch
                disabled={disabled || locked("trust_remote_code") || macRefuses("trust_remote_code")}
                color="warning"
                checked={value.trust_remote_code === true}
                onChange={(_, on) => set("trust_remote_code", on ? true : undefined)}
                slotProps={{ input: { "aria-label": t("engine.remote.label") } }}
              />
            </Row>
          </Section>
        </Grid>
      </Grid>

      {/* ── Every vLLM flag ────────────────────────────────────────── */}
      <Accordion variant="outlined" disableGutters>
        <AccordionSummary expandIcon={<ExpandMoreIcon />}>
          <Typography variant="subtitle2">
            {mac
              ? t(mac.runtimeVersion ? "engine.all.title_mac" : "engine.all.title_mac_nover", {
                  count: CATALOG.flags.filter((f) => !f.containerOnly && macAllowed!.has(f.key)).length,
                  version: mac.runtimeVersion,
                })
              : t("engine.all.title", { count: CATALOG.flags.length, version: CATALOG.vllmVersion })}
          </Typography>
        </AccordionSummary>
        <AccordionDetails>
          <AllFlags
            value={value}
            target={target}
            search={search}
            onSearch={setSearch}
            onlyChanged={onlyChanged}
            onOnlyChanged={setOnlyChanged}
            onSet={set}
            disabled={disabled}
            locked={locked}
            allowedKeys={macAllowed}
          />
          <Box sx={{ mt: 2 }}>
            <Typography variant="subtitle2" gutterBottom>
              {t("engine.extra.title")}
            </Typography>
            <TextField
              fullWidth
              multiline
              minRows={2}
              size="small"
              disabled={disabled}
              value={extra}
              placeholder="--max-num-batched-tokens 8192 --async-scheduling"
              onChange={(e) => onChange(value, e.target.value)}
              helperText={t("engine.extra.help")}
              slotProps={{ input: { sx: { fontFamily: "monospace", fontSize: "0.8rem" } } }}
            />
          </Box>
        </AccordionDetails>
      </Accordion>

      {/* ── What will run ──────────────────────────────────────────── */}
      <Box>
        <Stack direction="row" alignItems="center" spacing={1}>
          <Typography variant="caption" color="text.secondary">
            {target === "cluster" ? t("engine.preview.cluster") : t("engine.preview.container")}
          </Typography>
          <Tooltip title={copied ? t("nodes.onboard.copied") : t("common.copy")}>
            <IconButton
              size="small"
              onClick={() => {
                void navigator.clipboard?.writeText(preview).then(() => {
                  setCopied(true);
                  window.setTimeout(() => setCopied(false), 1500);
                });
              }}
            >
              <ContentCopyIcon sx={{ fontSize: 14 }} />
            </IconButton>
          </Tooltip>
        </Stack>
        <Box
          component="pre"
          data-testid="engine-preview"
          sx={{
            m: 0,
            p: 1,
            bgcolor: "action.hover",
            borderRadius: 1,
            fontFamily: "monospace",
            fontSize: "0.75rem",
            whiteSpace: "pre-wrap",
            wordBreak: "break-all",
          }}
        >
          {preview}
        </Box>
      </Box>
    </Stack>
  );
}

function warningText(t: (k: string, o?: Record<string, unknown>) => string, w: EngineWarning): string {
  switch (w.code) {
    case "context_over_model":
    case "context_over_memory":
      return t(`engine.warning.${w.code}`, { max: formatTokens(w.max) });
    case "unknown_tool_parser":
    case "unknown_reasoning_parser":
      return t(`engine.warning.${w.code}`, { value: w.value });
    case "extra_invalid":
      return t("engine.warning.extra_invalid", { tokens: w.tokens.join(" ") });
    case "json_invalid":
      return t("engine.warning.json_invalid", { flags: w.flags.join(" ") });
    default:
      return t(`engine.warning.${w.code}`);
  }
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <Card variant="outlined" sx={{ height: "100%" }}>
      <CardContent>
        <Typography variant="subtitle2" sx={{ mb: 1.5 }}>
          {title}
        </Typography>
        <Stack spacing={2}>{children}</Stack>
      </CardContent>
    </Card>
  );
}

function Row({
  label,
  help,
  chip,
  note,
  refused,
  children,
}: {
  label: string;
  help?: string;
  note?: string;
  /** Why a Mac does not offer this setting: the control is disabled, and this says why. */
  refused?: string;
  chip?: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <Box>
      <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: 0.5 }}>
        <Typography variant="body2" fontWeight={600}>
          {label}
        </Typography>
        {chip}
      </Stack>
      {children}
      {refused ? (
        // The reason replaces the help: one muted line instead of two paragraphs.
        <Stack direction="row" spacing={0.5} alignItems="flex-start" sx={{ mt: 0.5 }} data-testid="engine-refused">
          <LockOutlinedIcon sx={{ fontSize: 14, mt: "2px", color: "text.secondary" }} aria-hidden />
          <Typography variant="caption" color="text.secondary" sx={{ lineHeight: 1.35 }}>
            {refused}
          </Typography>
        </Stack>
      ) : (
        help && (
          <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: 0.5, lineHeight: 1.35 }}>
            {help}
          </Typography>
        )
      )}
      {note && (
        <Typography variant="caption" color="warning.main" display="block" sx={{ mt: 0.5, lineHeight: 1.35 }}>
          {note}
        </Typography>
      )}
    </Box>
  );
}

function TriRow({
  label,
  help,
  value,
  onChange,
  disabled,
  chip,
  note,
  refused,
  disabledValues,
}: {
  note?: string;
  refused?: string;
  /** Choices that cannot be picked (a Mac refuses them). */
  disabledValues?: Tri[];
  label: string;
  help: string;
  value: Tri;
  onChange: (v: Tri) => void;
  disabled?: boolean;
  chip?: React.ReactNode;
}) {
  const { t } = useTranslation();
  return (
    <Row label={label} help={help} chip={chip} note={note} refused={refused}>
      <ToggleButtonGroup
        exclusive
        size="small"
        value={value}
        disabled={disabled}
        onChange={(_, v: Tri | null) => v && onChange(v)}
      >
        <ToggleButton value="auto" disabled={disabledValues?.includes("auto")} sx={{ textTransform: "none" }}>
          {t("engine.auto")}
        </ToggleButton>
        <ToggleButton value="on" disabled={disabledValues?.includes("on")} sx={{ textTransform: "none" }}>
          {t("engine.on")}
        </ToggleButton>
        <ToggleButton value="off" disabled={disabledValues?.includes("off")} sx={{ textTransform: "none" }}>
          {t("engine.off")}
        </ToggleButton>
      </ToggleButtonGroup>
    </Row>
  );
}

function AllFlags({
  value,
  target,
  search,
  onSearch,
  onlyChanged,
  onOnlyChanged,
  onSet,
  disabled,
  locked,
  allowedKeys,
}: {
  allowedKeys: Set<string> | null;
  value: EngineConfig;
  target: EngineTarget;
  search: string;
  onSearch: (s: string) => void;
  onlyChanged: boolean;
  onOnlyChanged: (v: boolean) => void;
  onSet: (key: string, v: EngineValue | undefined) => void;
  disabled?: boolean;
  locked: (key: string) => boolean;
}) {
  const { t } = useTranslation();
  const q = search.trim().toLowerCase();
  const shown = CATALOG.flags.filter((f) => {
    if (f.containerOnly && target === "cluster") return false;
    if (allowedKeys && !allowedKeys.has(f.key)) return false;
    if (q) return f.flag.includes(q.replace(/^--/, "")) || (f.help ?? "").toLowerCase().includes(q);
    return !onlyChanged || f.key in value;
  });
  return (
    <Stack spacing={1.5}>
      <Stack direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }}>
        <TextField
          size="small"
          fullWidth
          value={search}
          onChange={(e) => onSearch(e.target.value)}
          placeholder={t("engine.all.search")}
          slotProps={{
            input: {
              startAdornment: (
                <InputAdornment position="start">
                  <SearchIcon fontSize="small" />
                </InputAdornment>
              ),
            },
          }}
        />
        <FormControlLabel
          sx={{ whiteSpace: "nowrap" }}
          control={<Switch size="small" checked={onlyChanged} onChange={(_, v) => onOnlyChanged(v)} />}
          label={t("engine.all.only_set")}
        />
      </Stack>
      {shown.length === 0 && (
        <Typography variant="body2" color="text.secondary">
          {q ? t("engine.all.no_match") : t("engine.all.none_set")}
        </Typography>
      )}
      {shown.slice(0, 80).map((def) => (
        <FlagRow key={def.key} def={def} value={value[def.key]} onSet={onSet} disabled={disabled} locked={locked(def.key)} />
      ))}
      {shown.length > 80 && (
        <Typography variant="caption" color="text.secondary">
          {t("engine.all.more", { count: shown.length - 80 })}
        </Typography>
      )}
    </Stack>
  );
}

function FlagRow({
  def,
  value,
  onSet,
  disabled: disabledProp,
  locked,
}: {
  def: FlagDef;
  value: EngineValue | undefined;
  onSet: (key: string, v: EngineValue | undefined) => void;
  disabled?: boolean;
  locked?: boolean;
}) {
  const { t } = useTranslation();
  const disabled = disabledProp || locked;
  const defaultText = def.default !== undefined ? String(def.default) : t("engine.auto");
  let control: React.ReactNode;
  if (def.type === "boolean") {
    control = (
      <TextField
        select
        size="small"
        sx={{ minWidth: 140 }}
        disabled={disabled}
        value={value === undefined ? "" : value ? "true" : "false"}
        onChange={(e) => onSet(def.key, e.target.value === "" ? undefined : e.target.value === "true")}
        slotProps={{ select: { displayEmpty: true } }}
      >
        <MenuItem value="">{t("engine.default_is", { value: defaultText })}</MenuItem>
        <MenuItem value="true">{t("engine.on")}</MenuItem>
        <MenuItem value="false">{t("engine.off")}</MenuItem>
      </TextField>
    );
  } else if (def.type === "enum" && def.choices) {
    control = (
      <TextField
        select
        size="small"
        sx={{ minWidth: 180 }}
        disabled={disabled}
        value={value === undefined ? "" : String(value)}
        onChange={(e) => onSet(def.key, e.target.value || undefined)}
        slotProps={{ select: { displayEmpty: true } }}
      >
        <MenuItem value="">{t("engine.default_is", { value: defaultText })}</MenuItem>
        {def.choices.map((c) => (
          <MenuItem key={c} value={c}>
            {c}
          </MenuItem>
        ))}
        {/* A stored value that is no longer offered stays visible, so it can be changed. */}
        {value !== undefined && !def.choices.includes(String(value)) && (
          <MenuItem value={String(value)} disabled>
            {String(value)}
          </MenuItem>
        )}
      </TextField>
    );
  } else if (def.type === "json") {
    // Kept as the JSON text it is typed in; a cluster reads it into an object.
    const problem = jsonProblem(value);
    control = (
      <TextField
        size="small"
        multiline
        minRows={1}
        maxRows={6}
        sx={{ minWidth: 260, "& textarea": { fontFamily: "monospace", fontSize: 12 } }}
        disabled={disabled}
        placeholder={def.default !== undefined ? defaultText : '{"key": "value"}'}
        value={value === undefined ? "" : String(value)}
        error={problem !== null}
        helperText={problem !== null ? t(`engine.json_${problem}`) : undefined}
        onChange={(e) => onSet(def.key, e.target.value === "" ? undefined : e.target.value)}
        slotProps={{ htmlInput: { "data-testid": `engine-json-${def.flag}` } }}
      />
    );
  } else {
    const numeric = def.type === "integer" || def.type === "number";
    control = (
      <TextField
        size="small"
        sx={{ minWidth: 180 }}
        disabled={disabled}
        type={numeric ? "number" : "text"}
        placeholder={defaultText}
        value={value === undefined ? "" : String(value)}
        onChange={(e) => {
          const raw = e.target.value;
          if (raw === "") onSet(def.key, undefined);
          else onSet(def.key, numeric && !Number.isNaN(Number(raw)) ? Number(raw) : raw);
        }}
      />
    );
  }
  return (
    <Stack
      direction={{ xs: "column", md: "row" }}
      spacing={1.5}
      sx={{ borderTop: 1, borderColor: "divider", pt: 1 }}
      data-testid={`engine-flag-${def.flag}`}
    >
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography variant="body2" sx={{ fontFamily: "monospace", color: value !== undefined ? "primary.main" : undefined }}>
          --{def.flag}
        </Typography>
        {def.help && (
          <Typography variant="caption" color="text.secondary" sx={{ display: "block", lineHeight: 1.35 }}>
            {def.help}
          </Typography>
        )}
        {locked && (
          <Typography variant="caption" color="warning.main" sx={{ display: "block", lineHeight: 1.35 }}>
            {t("engine.admin_only")}
          </Typography>
        )}
      </Box>
      <Stack direction="row" spacing={0.5} alignItems="flex-start">
        {control}
        {value !== undefined && (
          <Tooltip title={t("engine.reset_one")}>
            <IconButton size="small" disabled={disabled} onClick={() => onSet(def.key, undefined)}>
              <RestartAltIcon fontSize="small" />
            </IconButton>
          </Tooltip>
        )}
      </Stack>
    </Stack>
  );
}
