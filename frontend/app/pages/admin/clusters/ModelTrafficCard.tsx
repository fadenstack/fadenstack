/**
 * How the gateway reaches this cluster's models: over mutual TLS through the
 * head's model-TLS proxy, or still over plain HTTP.
 *
 * A cluster started before model TLS keeps its Serve listening on the network
 * until Serve starts again; moving it restarts the models, so it is a button
 * with a confirmation in the card, not something that happens on its own.
 *
 * Where the proxy cannot be used here (``off_reason``), a new Serve is not
 * started on the network unless a superuser allows an open listener for the
 * cluster (``serve_open_listener``); the card says why and holds that switch.
 */
import { useCallback, useEffect, useState } from "react";
import { useTranslation } from "react-i18next";

import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Card from "@mui/material/Card";
import CardContent from "@mui/material/CardContent";
import Chip from "@mui/material/Chip";
import FormControlLabel from "@mui/material/FormControlLabel";
import FormHelperText from "@mui/material/FormHelperText";
import Stack from "@mui/material/Stack";
import Switch from "@mui/material/Switch";
import Typography from "@mui/material/Typography";
import LockIcon from "@mui/icons-material/Lock";
import LockOpenIcon from "@mui/icons-material/LockOpen";

import { auth } from "~/api/auth";
import { inferenceApi, type ModelTlsStatus } from "~/api/inference";
import RestartConfirm from "./RestartConfirm";

interface ModelTrafficCardProps {
  environmentId: string;
  /** A Mac environment: one machine, so the text names the Mac, not a head machine. */
  standalone?: boolean;
  /** Serve was shut down: the deployments are being applied again. */
  onMoved?: () => void;
}

export default function ModelTrafficCard({ environmentId, onMoved, standalone = false }: ModelTrafficCardProps) {
  const { t } = useTranslation();
  const [status, setStatus] = useState<ModelTlsStatus | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [moving, setMoving] = useState(false);
  const [moved, setMoved] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [opening, setOpening] = useState(false);
  const [saving, setSaving] = useState(false);
  // Unknown counts as not a superuser: the switch stays locked until the answer is in.
  const [superuser, setSuperuser] = useState(false);

  useEffect(() => {
    let live = true;
    auth.me().then(
      (u) => live && setSuperuser(u.is_superuser),
      () => undefined,
    );
    return () => {
      live = false;
    };
  }, []);

  const load = useCallback(async () => {
    try {
      setStatus(await inferenceApi.modelTls(environmentId));
    } catch {
      setStatus(null); // an older backend: say nothing rather than something wrong
    }
  }, [environmentId]);

  useEffect(() => {
    void load();
  }, [load]);

  async function move() {
    setMoving(true);
    setError(null);
    try {
      const result = await inferenceApi.moveBehindModelTls(environmentId);
      setMoved(result.moved);
      setConfirming(false);
      onMoved?.();
      void load();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : t("common.action_failed"));
    } finally {
      setMoving(false);
    }
  }

  async function setOpenListener(on: boolean) {
    setSaving(true);
    setError(null);
    try {
      // The cluster's config is replaced as a whole: start from what it holds now.
      const env = await inferenceApi.getEnvironment(environmentId);
      await inferenceApi.updateEnvironment(environmentId, { config: { ...env.config, serve_open_listener: on } });
      setOpening(false);
      void load();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : t("common.action_failed"));
    } finally {
      setSaving(false);
    }
  }

  if (status === null) return null;
  const plain = status.plain.length;
  const protectedCount = status.protected.length;
  const reason = status.off_reason ?? null;
  const allowed = status.open_listener_allowed === true;
  if (!status.enabled && plain === 0 && reason === null) return null;
  if (plain === 0 && protectedCount === 0 && moved === null && reason === null && !allowed) return null;

  return (
    <Card variant="outlined" data-testid="model-traffic">
      <CardContent>
        <Stack direction={{ xs: "column", sm: "row" }} spacing={2} alignItems={{ sm: "flex-start" }}>
          <Box sx={{ flexGrow: 1 }}>
            <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: 0.5 }}>
              <Typography variant="subtitle2">{t("clusters.model_tls.title")}</Typography>
              {plain === 0 ? (
                <Chip size="small" color="success" icon={<LockIcon />} label={t("clusters.model_tls.encrypted")} />
              ) : (
                <Chip size="small" color="warning" icon={<LockOpenIcon />} label={t("clusters.model_tls.plain", { count: plain })} />
              )}
            </Stack>
            <Typography variant="body2" color="text.secondary">
              {plain === 0 ? t(standalone ? "clusters.model_tls.encrypted_detail_standalone" : "clusters.model_tls.encrypted_detail") : t("clusters.model_tls.plain_detail")}
            </Typography>
          </Box>
          {plain > 0 && status.can_move && !confirming && (
            <Button size="small" variant="outlined" onClick={() => setConfirming(true)} sx={{ flexShrink: 0 }}>
              {t("clusters.model_tls.move")}
            </Button>
          )}
        </Stack>

        {plain > 0 && !status.head_supported && (
          <Alert severity="info" sx={{ mt: 2 }}>
            {t(standalone ? "clusters.model_tls.update_agent_standalone" : "clusters.model_tls.update_agent")}
          </Alert>
        )}
        {reason !== null && (
          <Alert severity="warning" sx={{ mt: 2 }} data-model-tls-off={reason}>
            {t(`clusters.model_tls.off.${reason}`)}{" "}
            {allowed ? t("clusters.model_tls.open_allowed") : t("clusters.model_tls.open_refused")}
          </Alert>
        )}
        {(reason !== null || allowed) && (
          <Box sx={{ mt: 2 }}>
            <FormControlLabel
              control={
                <Switch
                  checked={allowed}
                  disabled={saving || opening || (!allowed && !superuser)}
                  onChange={(_, on) => (on ? setOpening(true) : void setOpenListener(false))}
                  inputProps={{ "aria-describedby": `open-listener-help-${environmentId}` }}
                  data-open-listener
                />
              }
              label={t("clusters.model_tls.open_listener")}
            />
            <FormHelperText id={`open-listener-help-${environmentId}`}>
              {superuser || allowed ? t("clusters.model_tls.open_listener_help") : t("clusters.model_tls.open_superuser_only")}
            </FormHelperText>
          </Box>
        )}
        {opening && (
          <RestartConfirm
            confirmLabel={t("clusters.model_tls.open_confirm")}
            busy={saving}
            onConfirm={() => void setOpenListener(true)}
            onCancel={() => setOpening(false)}
          >
            {t("clusters.model_tls.open_warning")}
          </RestartConfirm>
        )}
        {confirming && (
          <RestartConfirm
            confirmLabel={t("clusters.model_tls.move_confirm")}
            busy={moving}
            onConfirm={move}
            onCancel={() => setConfirming(false)}
          >
            {t("clusters.model_tls.move_warning")}
          </RestartConfirm>
        )}
        {moved !== null && (
          <Alert severity="success" sx={{ mt: 2 }}>
            {t("clusters.model_tls.moved", { count: moved })}
          </Alert>
        )}
        {error && (
          <Alert severity="error" sx={{ mt: 2 }}>
            {error}
          </Alert>
        )}
      </CardContent>
    </Card>
  );
}
