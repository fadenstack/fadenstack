/**
 * Whether the head machine runs models, or only coordinates the cluster.
 *
 * Off (``head_runs_models: false`` in the cluster's config), the head starts
 * with no accelerator for Ray: Ray's control store and Serve's controller and
 * proxy stay there, and the models run on the other machines. Meant for a head
 * that is also the Fadenstack server's host. Ray reads a machine's resources
 * only when it starts, so switching restarts the cluster, after a confirmation.
 *
 * The server refuses it off on a cluster of one machine. The card shows from
 * two machines, or while it is off, so it can be switched back on.
 */
import { useState } from "react";
import { useTranslation } from "react-i18next";

import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Card from "@mui/material/Card";
import CardContent from "@mui/material/CardContent";
import Chip from "@mui/material/Chip";
import FormControlLabel from "@mui/material/FormControlLabel";
import FormHelperText from "@mui/material/FormHelperText";
import Stack from "@mui/material/Stack";
import Switch from "@mui/material/Switch";
import Typography from "@mui/material/Typography";

import { inferenceApi, type InferenceEnvironment } from "~/api/inference";
import RestartConfirm from "./RestartConfirm";

interface HeadModelsCardProps {
  cluster: InferenceEnvironment | null;
  /** How many machines the cluster has. */
  machines: number;
  /** The setting was saved: the cluster restarts. */
  onSwitched?: () => void;
}

export default function HeadModelsCard({ cluster, machines, onSwitched }: HeadModelsCardProps) {
  const { t } = useTranslation();
  // The value waiting for the operator's confirmation, if any.
  const [pending, setPending] = useState<boolean | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (cluster === null) return null;
  const on = cluster.config?.head_runs_models !== false;
  if (on && machines < 2) return null;
  const observed = cluster.observed_status ?? {};
  // What the head was last started with; a cluster that came up before this
  // setting was recorded was started with its accelerator offered.
  const applied = observed.head_runs_models !== false;
  const restarting =
    observed.converged_generation != null && applied !== on && cluster.desired_state === "running";
  const id = cluster.id;

  async function save(next: boolean) {
    setSaving(true);
    setError(null);
    try {
      // The cluster's config is replaced as a whole: start from what it holds now.
      const env = await inferenceApi.getEnvironment(id);
      await inferenceApi.updateEnvironment(id, { config: { ...env.config, head_runs_models: next } });
      setPending(null);
      onSwitched?.();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : t("common.action_failed"));
    } finally {
      setSaving(false);
    }
  }

  const chip = restarting ? (
    <Chip size="small" color="info" label={t("clusters.head_models.restarting")} />
  ) : (
    <Chip size="small" label={t(on ? "clusters.head_models.runs" : "clusters.head_models.coordinates")} />
  );

  return (
    <Card variant="outlined" data-testid="head-models">
      <CardContent>
        <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: 0.5 }}>
          <Typography variant="subtitle2">{t("clusters.head_models.title")}</Typography>
          {chip}
        </Stack>
        <Typography variant="body2" color="text.secondary">
          {t(on ? "clusters.head_models.runs_detail" : "clusters.head_models.coordinates_detail")}
        </Typography>
        <Box sx={{ mt: 2 }}>
          <FormControlLabel
            control={
              <Switch
                checked={pending ?? on}
                disabled={saving || pending !== null}
                onChange={(_, next) => setPending(next)}
                inputProps={{ "aria-describedby": `head-models-help-${id}` }}
              />
            }
            label={t("clusters.head_models.switch")}
          />
          <FormHelperText id={`head-models-help-${id}`}>{t("clusters.head_models.help")}</FormHelperText>
        </Box>
        {pending !== null && (
          <RestartConfirm
            confirmLabel={t("clusters.head_models.restart_confirm")}
            busy={saving}
            onConfirm={() => void save(pending)}
            onCancel={() => setPending(null)}
          >
            {t(pending ? "clusters.head_models.on_warning" : "clusters.head_models.off_warning")}
          </RestartConfirm>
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
