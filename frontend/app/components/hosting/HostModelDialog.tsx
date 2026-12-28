/**
 * Host a model on a cluster: where, how big, how vLLM runs it, under what name.
 *
 * A picture model (one that makes pictures from a prompt) runs in the
 * runtime's image app rather than vLLM: its settings step asks for steps,
 * guidance and size instead of vLLM's flags.
 *
 * One dialog for every way in. From the marketplace it hosts a Hugging Face
 * repository (the server downloads it first when it does not keep it); from a
 * cluster or the deployments list it offers the models the server already
 * keeps, including ones registered from a local path. The fit check sizes the
 * copy, the suggested settings fill the engine form, and the operator sees
 * both before anything starts.
 */
import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { useNavigate } from "react-router";

import { confirmDeploymentApproval, inferenceApi } from "~/api/inference";
import type { Model } from "~/api/llm";
import { errorCode, marketplaceApi, type Fit, type MarketCluster, type MarketDetail } from "~/api/marketplace";
import { EngineSettingsEditor } from "~/components/engine/EngineSettingsEditor";
import { PictureSettings } from "~/components/hosting/PictureSettings";
import { ImagesOffNote } from "~/components/hosting/ImagesOffNote";
import { RecipeNotice } from "~/components/hosting/RecipeNotice";
import { useImageGeneration } from "~/lib/useImageGeneration";
import { ExperimentalChip } from "~/components/macs/ExperimentalChip";
import { MacFitPanel } from "~/components/macs/MacFitPanel";
import { formatBytes, parseExtraFlags, type EngineConfig } from "~/lib/engine";
import {
  DEPLOYMENT_NAME,
  PICTURE_SETTINGS,
  buildSpec,
  copiesBesideServer,
  defaultGpuChoice,
  deployableModels,
  fitDetail,
  fitSummary,
  formatParams,
  gpuChoiceLabel,
  gpuChoices,
  shareBesideServer,
  suggestChatName,
  suggestDeploymentName,
} from "~/lib/hosting";

import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import CircularProgress from "@mui/material/CircularProgress";
import Dialog from "@mui/material/Dialog";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import LinearProgress from "@mui/material/LinearProgress";
import MenuItem from "@mui/material/MenuItem";
import Paper from "@mui/material/Paper";
import Radio from "@mui/material/Radio";
import Stack from "@mui/material/Stack";
import Step from "@mui/material/Step";
import StepLabel from "@mui/material/StepLabel";
import Stepper from "@mui/material/Stepper";
import TextField from "@mui/material/TextField";
import ToggleButton from "@mui/material/ToggleButton";
import ToggleButtonGroup from "@mui/material/ToggleButtonGroup";
import Typography from "@mui/material/Typography";

type StepId = "model" | "where" | "settings" | "review";

export interface HostModelDialogProps {
  open: boolean;
  onClose: () => void;
  onHosted: (deploymentId: string) => void;
  /** A Hugging Face repository to host; downloaded first if the server does not keep it. */
  repoId?: string | null;
  /** Models the server keeps, offered when no repository is given. */
  models?: Model[];
  /** One of *models* to host, chosen already: the dialog opens on where. */
  keptModelId?: string | null;
  /** The cluster to preselect. */
  clusterId?: string | null;
  /** Opened from a cluster's own page: that cluster only. */
  lockCluster?: boolean;
}

const tone = { success: "success", info: "info", warning: "warning", error: "error", default: "default" } as const;

/** The engine settings for a copy of size *value*, given they were set for a copy of size *before*. */
function sizedConfig(config: EngineConfig, before: number, value: number): EngineConfig {
  const next = { ...config };
  if (value < 1) {
    // A shared card: the copy takes its share and no more.
    const share = Math.round(value * 100) / 100;
    const asked = Number(next.gpu_memory_utilization);
    next.gpu_memory_utilization = Number.isFinite(asked) && asked > 0 ? Math.min(asked, share) : share;
  } else if (before < 1 && Number(next.gpu_memory_utilization) <= before + 1e-6) {
    // A whole card again: the share set for sharing would waste it.
    delete next.gpu_memory_utilization;
  }
  return next;
}

export function HostModelDialog({
  open,
  onClose,
  onHosted,
  repoId,
  models = [],
  clusterId,
  lockCluster = false,
  keptModelId = null,
}: HostModelDialogProps) {
  const { t } = useTranslation();
  const navigate = useNavigate();

  const chosenAlready = Boolean(repoId || keptModelId);
  const steps: StepId[] = chosenAlready ? ["where", "settings", "review"] : ["model", "where", "settings", "review"];
  const [step, setStep] = useState<StepId>(steps[0]);
  const [keptId, setKeptId] = useState<string>("");
  const [clusters, setClusters] = useState<MarketCluster[] | null>(null);
  const [cluster, setCluster] = useState<string>(clusterId ?? "");
  const [detail, setDetail] = useState<MarketDetail | null>(null);
  const [detailState, setDetailState] = useState<"idle" | "loading" | "failed">("idle");
  const [detailError, setDetailError] = useState<string | null>(null);
  const [gpus, setGpus] = useState<number>(1);
  const [copies, setCopies] = useState<number>(1);
  const [config, setConfig] = useState<EngineConfig>({});
  const [extra, setExtra] = useState("");
  const [edited, setEdited] = useState(false);
  const [name, setName] = useState("");
  const [chatName, setChatName] = useState("");
  const [revision, setRevision] = useState("");
  /** The machine every copy runs on; "" lets Ray place them. */
  const [machine, setMachine] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const kept = models.find((m) => m.id === keptId);
  const repo = repoId ?? kept?.hf_repo_id ?? null;
  const offered = useMemo(() => deployableModels(models), [models]);

  // A fresh dialog each time it opens.
  useEffect(() => {
    if (!open) return;
    setStep(chosenAlready ? "where" : "model");
    setKeptId(keptModelId ?? "");
    setCluster(clusterId ?? "");
    setDetail(null);
    setDetailState("idle");
    setDetailError(null);
    setConfig({});
    setExtra("");
    setEdited(false);
    const preset = models.find((m) => m.id === keptModelId);
    setName(suggestDeploymentName(preset ?? repoId ?? ""));
    setChatName(suggestChatName(preset ?? repoId ?? ""));
    setRevision("");
    setMachine("");
    setCopies(1);
    setError(null);
    setBusy(false);
    let live = true;
    marketplaceApi
      .clusters()
      .then((list) => {
        if (!live) return;
        setClusters(list);
        if (!clusterId) {
          const usable = list.filter((c) => c.gpu_count > 0);
          if (usable.length === 1 || list.length === 1) setCluster((usable[0] ?? list[0]).environment_id);
        }
      })
      .catch((err) => live && setError(err instanceof Error ? err.message : String(err)));
    return () => {
      live = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, repoId, clusterId, keptModelId]);

  // What the model is and how it fits, measured against the chosen cluster.
  useEffect(() => {
    if (!open || !repo) return;
    let live = true;
    setDetailState("loading");
    setDetailError(null);
    marketplaceApi
      .detail(repo, cluster || null)
      .then((d) => {
        if (!live) return;
        setDetail(d);
        setDetailState("idle");
        if (!cluster && d.cluster_id && !lockCluster) setCluster(d.cluster_id);
      })
      .catch((err) => {
        if (!live) return;
        setDetail(null);
        setDetailState("failed");
        setDetailError(err instanceof Error ? err.message : String(err));
      });
    return () => {
      live = false;
    };
  }, [open, repo, cluster, lockCluster]);

  const chosen = (clusters ?? []).find((c) => c.environment_id === cluster) ?? null;
  // Another cluster has other machines.
  useEffect(() => setMachine(""), [cluster]);
  const fit: Fit | null = (cluster && detail?.fits[cluster]) || null;

  // A Mac's share, context and requests at once are one plan: when the operator changes what the plan
  // depends on, the backend re-plans it (the same function admission uses) and the share follows.
  const isMac = Boolean(chosen?.metal);
  const [planFit, setPlanFit] = useState<Fit | null>(null);
  const shareChosen = useRef(false);
  const askedContext = Number(config.max_model_len) || null;
  const askedSeqs = Number(config.max_num_seqs) || null;
  const askedDtype = typeof config.dtype === "string" ? config.dtype : null;
  useEffect(() => {
    setPlanFit(null);
    shareChosen.current = false;
  }, [open, repo, cluster]);
  useEffect(() => {
    if (!open || !repo || !cluster || !isMac || !detail) return;
    let live = true;
    shareChosen.current = false;
    const timer = window.setTimeout(() => {
      marketplaceApi
        .detail(repo, cluster, askedContext, { sequences: askedSeqs, dtype: askedDtype })
        .then((d) => {
          const planned = d.fits[cluster];
          if (!live || !planned) return;
          setPlanFit(planned);
          const share = planned.suggested_gpu_memory_utilization;
          if (planned.status === "fits" && share != null && !shareChosen.current) {
            setConfig((c) => (c.gpu_memory_utilization === share ? c : { ...c, gpu_memory_utilization: share }));
          }
        })
        .catch(() => undefined);
    }, 250);
    return () => {
      live = false;
      window.clearTimeout(timer);
    };
  }, [open, repo, cluster, isMac, detail, askedContext, askedSeqs, askedDtype]);
  const shownFit = planFit ?? fit;
  const pictures = detail?.model?.task === "images";
  // Off (or not yet known) means a picture model cannot be hosted from here.
  const imagesOn = useImageGeneration();
  const imagesBlocked = pictures && !imagesOn;
  // A picture model runs on one device or a share of one: never split across several.
  const choices = useMemo(
    () => gpuChoices(fit, chosen).filter((c) => !pictures || c.value <= 1),
    [fit, chosen, pictures],
  );
  // Beside the server, a copy of one whole accelerator that sets no share gets
  // the room the models there leave, shared among the copies, and asks Ray for
  // just that share (``machine_caps.fill_default_share``). The form says what
  // the server will write, not the engine's default or the whole accelerator.
  // A share set in the form or as an extra flag is the operator's: the server fills nothing in.
  const parsedExtra = parseExtraFlags(extra);
  const shareSet =
    config.gpu_memory_utilization !== undefined ||
    (!pictures && parsedExtra.config.gpu_memory_utilization !== undefined); // a picture model's extra text is not sent
  const beside = shareSet ? null : (chosen?.beside_server ?? null);
  // Copies of one accelerator share it beside the server; larger ones still take whole accelerators.
  const besideFor = (value: number) => beside !== null && value === 1;
  const maxCopiesFor = (value: number) =>
    beside !== null && besideFor(value)
      ? Math.max(1, copiesBesideServer(beside))
      : (choices.find((c) => Math.abs(c.value - value) < 1e-6)?.maxCopies ?? 1);
  const maxCopies = maxCopiesFor(gpus);
  const filledShare = shareBesideServer(beside, gpus, copies);
  let copiesHelp: string | undefined;
  if (beside !== null && besideFor(gpus)) {
    copiesHelp =
      copiesBesideServer(beside) === 0
        ? t("hosting.copies_help_server_full", { pct: Math.round(beside.min_share * 100) })
        : t("hosting.copies_help_server", { count: maxCopies, pct: Math.round((filledShare ?? 0) * 100) });
  }

  // The planned size follows the cluster; the suggested settings follow until the operator edits them.
  const gpusRef = useRef(gpus);
  gpusRef.current = gpus;
  useEffect(() => {
    if (!open) return;
    const value = defaultGpuChoice(fit, choices);
    const before = gpusRef.current;
    setGpus(value);
    setCopies(1);
    // Edited settings follow the size too: a share set for one cluster must
    // not ride along onto a whole card on another.
    setConfig((current) => sizedConfig(current, before, value));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, cluster, fit?.status, fit?.gpus_per_copy, choices.length]);

  useEffect(() => {
    if (!open || edited) return;
    setConfig({ ...(detail?.suggested.config ?? {}) });
  }, [open, detail, edited]);

  // Fewer copies fit once a share set by hand is cleared beside the server.
  useEffect(() => setCopies((c) => Math.min(c, maxCopies)), [maxCopies]);

  function pickKept(id: string) {
    setKeptId(id);
    const m = models.find((x) => x.id === id);
    setName(suggestDeploymentName(m));
    setChatName(suggestChatName(m));
    setDetail(null);
    setEdited(false);
    setConfig({});
  }

  function changeSize(value: number) {
    const before = gpus;
    setGpus(value);
    setCopies((c) => Math.min(c, maxCopiesFor(value)));
    setConfig((current) => sizedConfig(current, before, value));
  }

  const extraIssues = pictures ? [] : parsedExtra.issues;
  // A picture model takes picture settings only; a share's vLLM memory cap does not apply.
  const pictureConfig: EngineConfig = Object.fromEntries(
    Object.entries(config).filter(([k, v]) => (PICTURE_SETTINGS as readonly string[]).includes(k) && v !== "" && v != null),
  );
  const settingsCount = Object.keys(pictures ? pictureConfig : { ...config, ...parsedExtra.config }).length;
  // Where Ray puts a copy that shares a device it decides by the share alone.
  const offerMachine = Boolean(chosen && chosen.machines.length > 1 && (gpus < 1 || pictures));
  const nameOk = DEPLOYMENT_NAME.test(name.trim());
  // A runtime that cannot read the model's config stops it before its
  // weights are even looked at -- after the download, which is the waste.
  const cannotRun = Boolean(cluster && detail?.compatibility?.[cluster]?.status === "cannot_run");
  const fitBlocks = fit?.status === "too_large" || fit?.status === "no_accelerators" || cannotRun;
  const canNext: Record<StepId, boolean> = {
    model: Boolean(kept),
    where: Boolean(chosen) && !fitBlocks && !imagesBlocked && detailState !== "loading",
    settings: extraIssues.length === 0,
    review: nameOk && !busy && !imagesBlocked,
  };

  function next() {
    const i = steps.indexOf(step);
    if (i < steps.length - 1) setStep(steps[i + 1]);
  }
  function back() {
    const i = steps.indexOf(step);
    if (i > 0) setStep(steps[i - 1]);
  }

  async function host() {
    if (!chosen) return;
    setBusy(true);
    setError(null);
    const { config: extraConfig } = parseExtraFlags(extra);
    const engineConfig = pictures ? pictureConfig : { ...config, ...extraConfig };
    const pinned = offerMachine && machine ? machine : null;
    try {
      let deploymentId: string;
      if (kept) {
        const created = await inferenceApi.createDeployment({
          environment_id: chosen.environment_id,
          model_id: kept.id,
          name: name.trim(),
          spec: buildSpec({ copies, gpusPerCopy: gpus, chatName, engineConfig, pictures, machine: pinned }),
        });
        deploymentId = created.id;
      } else if (repo) {
        // The server builds the spec here; this one names the same engine settings.
        await confirmDeploymentApproval(
          buildSpec({ copies, gpusPerCopy: gpus, chatName, engineConfig, pictures, machine: pinned }),
        );
        const result = await marketplaceApi.host({
          repo_id: repo,
          environment_id: chosen.environment_id,
          name: name.trim(),
          alias: chatName.trim() || null,
          copies,
          gpus_per_copy: gpus,
          engine_config: engineConfig,
          ...(revision.trim() ? { revision: revision.trim() } : {}),
          ...(pinned ? { machine: pinned } : {}),
        });
        deploymentId = result.deployment_id;
      } else {
        return;
      }
      // Ask for convergence now: the operator is watching, and a pause reads as nothing happening.
      await inferenceApi.reconcileDeployment(deploymentId).catch(() => undefined);
      onHosted(deploymentId);
    } catch (err) {
      // The server's refusal is in English; the console shows the note in its own language.
      if (errorCode(err) === "images_disabled") setError(t("images_off.note"));
      else setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  const model = detail?.model;
  const title = repo ?? kept?.display_name ?? t("hosting.title_generic");
  // The server's files decide it, not the catalogue: a takeover adds an entry
  // for a model only the machines have, and this used to say the server kept it.
  // A model added from a local path has no repository to download from.
  const willDownload = kept && !kept.hf_repo_id ? false : !detail?.local?.on_server;
  // A picture pipeline is fetched whole (its components' files), and its files are not what
  // it takes served: Z-Image-Turbo's 32.8 GB of files take 20.5 GB in memory.
  const downloadBytes = pictures ? (model?.total_bytes ?? model?.weights_bytes) : model?.weights_bytes;

  return (
    <Dialog open={open} onClose={busy ? undefined : onClose} maxWidth="md" fullWidth>
      <DialogTitle sx={{ pb: 1 }}>
        {t("hosting.title", { model: title })}
        {isMac && (
          <Box component="span" sx={{ ml: 1, verticalAlign: "middle" }}>
            <ExperimentalChip />
          </Box>
        )}
      </DialogTitle>
      <Box sx={{ px: 3, pb: 1 }}>
        <Stepper activeStep={steps.indexOf(step)} alternativeLabel>
          {steps.map((s) => (
            <Step key={s}>
              <StepLabel>{t(`hosting.step.${s}`)}</StepLabel>
            </Step>
          ))}
        </Stepper>
      </Box>
      <DialogContent dividers sx={{ minHeight: 380 }}>
        <Stack spacing={2}>
          {imagesBlocked && <ImagesOffNote />}
          {error && <Alert severity="error">{error}</Alert>}

          {step === "model" && (
            <Stack spacing={1.5}>
              <Typography variant="body2" color="text.secondary">
                {t("hosting.model_intro")}
              </Typography>
              {offered.length === 0 && <Alert severity="info">{t("hosting.no_models")}</Alert>}
              <Stack spacing={1} sx={{ maxHeight: 360, overflowY: "auto" }}>
                {offered.map(({ model: m, detail: d }) => (
                  <Paper
                    key={m.id}
                    variant="outlined"
                    onClick={() => pickKept(m.id)}
                    sx={{
                      p: 1.25,
                      cursor: "pointer",
                      borderColor: keptId === m.id ? "primary.main" : undefined,
                    }}
                    data-testid={`host-kept-${m.id}`}
                  >
                    <Stack direction="row" spacing={1} alignItems="center">
                      <Radio size="small" checked={keptId === m.id} />
                      <Box>
                        <Typography variant="body1">{m.display_name}</Typography>
                        {d && (
                          <Typography variant="caption" color="text.secondary">
                            {d}
                          </Typography>
                        )}
                      </Box>
                    </Stack>
                  </Paper>
                ))}
              </Stack>
              <Box>
                <Button size="small" onClick={() => navigate("/admin/marketplace")}>
                  {t("hosting.find_more")}
                </Button>
              </Box>
            </Stack>
          )}

          {step === "where" && (
            <Box data-tour-id="hosting.where">
              <WhereStep
                clusters={clusters}
                cluster={cluster}
                onCluster={setCluster}
                lockCluster={lockCluster}
                detail={detail}
                detailState={detailState}
                detailError={detailError}
                hasRepo={Boolean(repo)}
                gpus={gpus}
                choices={choices}
                onGpus={changeSize}
                copies={copies}
                maxCopies={maxCopies}
                copiesHelp={copiesHelp}
                onCopies={setCopies}
                fit={shownFit}
                chosen={chosen}
                offerMachine={offerMachine}
                machine={machine}
                onMachine={setMachine}
              />
            </Box>
          )}

          {step === "settings" && pictures && !imagesBlocked && (
            <Box data-tour-id="hosting.settings">
              <PictureSettings
                value={config}
                suggested={detail?.suggested.config ?? {}}
                onChange={(v) => {
                  setEdited(true);
                  setConfig(v);
                }}
              />
            </Box>
          )}

          {step === "settings" && !pictures && (
            <Stack spacing={2} data-tour-id="hosting.settings">
              {detail?.recipe && (
                <RecipeNotice
                  recipe={detail.recipe}
                  value={config}
                  onChange={(v) => {
                    setEdited(true);
                    setConfig(v);
                  }}
                />
              )}
              {isMac && <MacFitPanel fit={shownFit} />}
              <EngineSettingsEditor
                value={config}
                extra={extra}
                target="cluster"
                filledShare={filledShare}
                mac={
                  chosen?.metal && detail?.metal_policy
                    ? {
                        policy: detail.metal_policy,
                        workingSetBytes: shownFit?.metal?.working_set_bytes ?? chosen.metal.working_set_bytes ?? null,
                        runtimeVersion: chosen.metal.runtime_version ?? null,
                      }
                    : undefined
                }
                onChange={(v, e) => {
                  // Only the share moved: the operator chose it, so the plan stops overriding it.
                  const only = (k: string) =>
                    v[k] !== config[k] && ["max_model_len", "max_num_seqs", "dtype"].every((o) => v[o] === config[o]);
                  if (only("gpu_memory_utilization")) shareChosen.current = true;
                  setEdited(true);
                  setConfig(v);
                  setExtra(e);
                }}
                model={{
                  repoId: repo ?? kept?.display_name ?? null,
                  maxContext: model?.max_context ?? null,
                  capabilities: model?.capabilities ?? [],
                  weightsBytes: model?.weights_bytes ?? null,
                  kvBytesPerToken: model?.kv_bytes_per_token ?? null,
                  needsRemoteCode: model?.needs_remote_code ?? false,
                  architecture: model?.architecture ?? null,
                }}
                hardware={{
                  gpuBytes: chosen?.gpu_bytes ?? null,
                  tensorParallel: gpus >= 1 ? gpus : 1,
                  maxContextThatFits: fit?.max_context ?? null,
                }}
                suggested={detail?.suggested}
              />
            </Stack>
          )}

          {step === "review" && (
            <Stack spacing={2} data-tour-id="hosting.review">
              <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
                <TextField
                  label={t("hosting.name_label")}
                  value={name}
                  fullWidth
                  error={Boolean(name) && !nameOk}
                  helperText={name && !nameOk ? t("hosting.name_invalid") : t("hosting.name_help")}
                  onChange={(e) => setName(e.target.value)}
                  slotProps={{ htmlInput: { "data-testid": "host-name" } }}
                />
                <TextField
                  label={pictures ? t("hosting.offer_label") : t("hosting.chat_label")}
                  value={chatName}
                  fullWidth
                  helperText={
                    chatName.trim()
                      ? pictures
                        ? t("hosting.offer_help")
                        : t("hosting.chat_help")
                      : t("hosting.chat_none")
                  }
                  onChange={(e) => setChatName(e.target.value)}
                  slotProps={{ htmlInput: { "data-testid": "host-chat-name" } }}
                />
              </Stack>

              <Paper variant="outlined" sx={{ p: 2 }}>
                <Stack spacing={0.75}>
                  <SummaryRow label={t("hosting.summary.model")} value={repo ?? kept?.display_name ?? "—"} />
                  <SummaryRow label={t("hosting.summary.cluster")} value={chosen?.name ?? "—"} />
                  {!isMac && (
                    <SummaryRow
                      label={t("hosting.summary.size")}
                      value={`${t("hosting.copies_value", { count: copies })} × ${gpuChoiceLabel(gpus, chosen?.accelerator)}`}
                    />
                  )}
                  {offerMachine && machine && <SummaryRow label={t("hosting.machine_label")} value={machine} />}
                  <SummaryRow
                    label={t("hosting.summary.settings")}
                    value={
                      pictures
                        ? settingsCount > 0
                          ? t("hosting.pictures_settings_count", { count: settingsCount })
                          : t("hosting.pictures_model_default")
                        : settingsCount > 0
                          ? t("hosting.settings_changed", { count: settingsCount })
                          : t("hosting.settings_default")
                    }
                  />
                </Stack>
              </Paper>

              {willDownload && !kept && (
                <TextField
                  label={t("hosting.revision_label")}
                  value={revision}
                  size="small"
                  fullWidth
                  helperText={t("hosting.revision_help")}
                  onChange={(e) => setRevision(e.target.value)}
                  slotProps={{ htmlInput: { "data-testid": "host-revision", spellCheck: false } }}
                />
              )}
              {willDownload && (
                <Alert severity="info" data-testid="host-download-note">
                  {downloadBytes
                    ? t(isMac ? "hosting.download_note_size_mac" : "hosting.download_note_size", { size: formatBytes(downloadBytes) })
                    : t(isMac ? "hosting.download_note_mac" : "hosting.download_note")}
                </Alert>
              )}
              {!willDownload && <Alert severity="success">{t("hosting.kept_note")}</Alert>}
              {!isMac && fit && fit.status === "fits" && copies > fit.copies_now && (
                <Alert severity="warning">{t("hosting.busy_warning", { count: fit.copies_now })}</Alert>
              )}
            </Stack>
          )}

          {busy && (
            <Box>
              <Typography variant="body2" sx={{ mb: 0.5 }}>
                {t("hosting.creating")}
              </Typography>
              <LinearProgress />
            </Box>
          )}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={busy}>
          {t("common.cancel")}
        </Button>
        <Box sx={{ flexGrow: 1 }} />
        {steps.indexOf(step) > 0 && (
          <Button onClick={back} disabled={busy}>
            {t("common.back")}
          </Button>
        )}
        {step !== "review" ? (
          <Button variant="contained" disabled={!canNext[step]} onClick={next} data-testid="host-next">
            {t("common.next")}
          </Button>
        ) : (
          <Button variant="contained" disabled={!canNext.review} onClick={() => void host()} data-testid="host-submit">
            {t("hosting.host")}
          </Button>
        )}
      </DialogActions>
    </Dialog>
  );
}

function SummaryRow({ label, value }: { label: string; value: string }) {
  return (
    <Stack direction="row" spacing={2}>
      <Typography variant="body2" color="text.secondary" sx={{ minWidth: 140 }}>
        {label}
      </Typography>
      <Typography variant="body2" sx={{ wordBreak: "break-all" }}>
        {value}
      </Typography>
    </Stack>
  );
}

interface WhereStepProps {
  clusters: MarketCluster[] | null;
  cluster: string;
  onCluster: (id: string) => void;
  lockCluster: boolean;
  detail: MarketDetail | null;
  detailState: "idle" | "loading" | "failed";
  detailError: string | null;
  hasRepo: boolean;
  gpus: number;
  choices: { value: number; maxCopies: number }[];
  onGpus: (v: number) => void;
  copies: number;
  maxCopies: number;
  /** In place of the cluster's room at this size: what the models beside the server leave. */
  copiesHelp?: string;
  onCopies: (n: number) => void;
  fit: Fit | null;
  chosen: MarketCluster | null;
  offerMachine: boolean;
  machine: string;
  onMachine: (name: string) => void;
}

function WhereStep({
  clusters,
  cluster,
  onCluster,
  lockCluster,
  detail,
  detailState,
  detailError,
  hasRepo,
  gpus,
  choices,
  onGpus,
  copies,
  maxCopies,
  copiesHelp,
  onCopies,
  fit,
  chosen,
  offerMachine,
  machine,
  onMachine,
}: WhereStepProps) {
  const { t } = useTranslation();
  const navigate = useNavigate();

  if (clusters === null) {
    return (
      <Box sx={{ display: "flex", justifyContent: "center", p: 4 }}>
        <CircularProgress />
      </Box>
    );
  }
  if (clusters.length === 0) {
    return (
      <Alert
        severity="info"
        action={
          <Button size="small" onClick={() => navigate("/admin/clusters")}>
            {t("hosting.go_to_clusters")}
          </Button>
        }
      >
        {t("hosting.no_clusters")}
      </Alert>
    );
  }
  const shown = lockCluster ? clusters.filter((c) => c.environment_id === cluster) : clusters;
  const model = detail?.model;
  const params = formatParams(model?.params_b, model?.active_params_b);

  return (
    <Stack spacing={2}>
      {model && (
        <Typography variant="body2" color="text.secondary">
          {[params, model.weights_bytes ? formatBytes(model.weights_bytes) : null, model.quantization?.toUpperCase()]
            .filter(Boolean)
            .join(" · ")}
        </Typography>
      )}
      {hasRepo && detailState === "failed" && (
        <Alert severity="warning">{t("hosting.no_fit", { error: detailError ?? "" })}</Alert>
      )}
      {!hasRepo && <Alert severity="info">{t("hosting.local_no_fit")}</Alert>}

      {hasRepo && chosen?.metal && <MacFitPanel fit={fit} />}

      <Typography variant="subtitle2">{t("hosting.where_title")}</Typography>
      <Stack spacing={1}>
        {shown.map((c) => {
          const f = detail?.fits[c.environment_id] ?? null;
          const summary = hasRepo && detail ? fitSummary(f) : null;
          const compat = hasRepo ? (detail?.compatibility?.[c.environment_id] ?? null) : null;
          // A cluster that has reported no accelerator is not refused: the
          // agent may have only just joined, and a CPU-only cluster is a choice.
          // One whose runtime cannot load the model is: it would fail to start.
          const blocked = f?.status === "too_large" || compat?.status === "cannot_run";
          return (
            <Paper
              key={c.environment_id}
              variant="outlined"
              onClick={() => !blocked && onCluster(c.environment_id)}
              sx={{
                p: 1.5,
                cursor: blocked ? "not-allowed" : "pointer",
                opacity: blocked ? 0.6 : 1,
                borderColor: cluster === c.environment_id ? "primary.main" : undefined,
              }}
              data-testid={`host-cluster-${c.environment_id}`}
            >
              <Stack direction="row" spacing={1} alignItems="flex-start">
                <Radio size="small" checked={cluster === c.environment_id} disabled={blocked} sx={{ mt: -0.5 }} />
                <Box sx={{ flexGrow: 1 }}>
                  <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap" useFlexGap>
                    <Typography variant="body1" fontWeight={600}>
                      {c.name}
                    </Typography>
                    {summary && <Chip size="small" label={summary.label} color={tone[summary.tone]} />}
                    {compat?.status === "cannot_run" && (
                      <Chip size="small" color="error" label={t("hosting.cannot_run")} data-testid="host-cannot-run" />
                    )}
                    {compat?.status === "may_not_run" && (
                      <Chip size="small" color="warning" label={t("hosting.may_not_run")} data-testid="host-may-not-run" />
                    )}
                  </Stack>
                  <Typography variant="body2" color="text.secondary">
                    {c.gpu_count > 0
                      ? t("hosting.cluster_hardware", {
                          count: c.gpu_count,
                          accelerator: c.accelerator ?? t("hosting.an_accelerator"),
                          memory: formatBytes(c.gpu_bytes),
                        })
                      : t("hosting.cluster_no_gpus")}
                  </Typography>
                  {f && hasRepo && (
                    <Typography variant="caption" color="text.secondary">
                      {fitDetail(f, c)}
                    </Typography>
                  )}
                  {compat && (compat.status === "cannot_run" || compat.status === "may_not_run") && (
                    <Typography
                      variant="caption"
                      component="p"
                      color={compat.status === "cannot_run" ? "error" : "warning.main"}
                      data-testid={`host-compat-${c.environment_id}`}
                    >
                      {compat.code === "model_type_unknown"
                        ? t("hosting.compat_model_type", {
                            type: compat.model_type ?? "",
                            transformers: compat.transformers_version ?? "?",
                            vllm: compat.vllm_version ?? "?",
                            saved: compat.model_transformers_version ?? "?",
                          })
                        : compat.code === "architecture_not_native"
                          ? t("hosting.compat_architecture", {
                              architecture: compat.architectures.join(", "),
                              vllm: compat.vllm_version ?? "?",
                            })
                          : compat.message}
                    </Typography>
                  )}
                </Box>
              </Stack>
            </Paper>
          );
        })}
      </Stack>
      {detailState === "loading" && <LinearProgress />}

      {/* A Mac runs one model on its one machine: no size per copy, no copies to pick. */}
      {chosen && choices.length > 0 && !chosen.metal && (
        <Stack spacing={1.5}>
          <Typography variant="subtitle2">{t("hosting.size_title")}</Typography>
          <ToggleButtonGroup
            exclusive
            size="small"
            value={gpus}
            onChange={(_, v: number | null) => v !== null && onGpus(v)}
            sx={{ flexWrap: "wrap" }}
          >
            {choices.map((c) => (
              <ToggleButton key={c.value} value={c.value} data-testid={`host-gpus-${c.value}`} sx={{ textTransform: "none" }}>
                {gpuChoiceLabel(c.value, chosen.accelerator)}
              </ToggleButton>
            ))}
          </ToggleButtonGroup>
          <Typography variant="caption" color="text.secondary">
            {gpus < 1
              ? t("hosting.size_share_help")
              : gpus > 1
                ? t("hosting.size_split_help", { count: gpus })
                : fit?.status === "fits"
                  ? t("hosting.size_one_help")
                  : ""}
          </Typography>

          <Stack direction="row" spacing={2} alignItems="center">
            <TextField
              label={t("hosting.copies_label")}
              type="number"
              size="small"
              value={copies}
              sx={{ width: 140 }}
              slotProps={{ htmlInput: { min: 1, max: maxCopies, "data-testid": "host-copies" } }}
              onChange={(e) => onCopies(Math.min(maxCopies, Math.max(1, Number(e.target.value) || 1)))}
            />
            <Typography variant="caption" color="text.secondary">
              {copiesHelp ?? t("hosting.copies_help", { count: maxCopies })}
            </Typography>
          </Stack>

          {offerMachine && (
            <TextField
              select
              size="small"
              label={t("hosting.machine_label")}
              value={machine}
              onChange={(e) => onMachine(e.target.value)}
              helperText={t("hosting.machine_help")}
              sx={{ maxWidth: 420 }}
              slotProps={{
                htmlInput: { "data-testid": "host-machine" },
                // "Any machine" is a choice too: shown, not a blank box.
                select: { displayEmpty: true },
                inputLabel: { shrink: true },
              }}
            >
              <MenuItem value="">{t("hosting.machine_any")}</MenuItem>
              {chosen.machines.map((m) => {
                const free = m.gpus.reduce((sum, g) => sum + (g.free_bytes ?? 0), 0);
                return (
                  <MenuItem key={m.node_id} value={m.name}>
                    {free > 0 ? `${m.name} · ${formatBytes(free)}` : m.name}
                  </MenuItem>
                );
              })}
            </TextField>
          )}
        </Stack>
      )}
    </Stack>
  );
}
