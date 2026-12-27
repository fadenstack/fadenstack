/**
 * The machine that also runs the Fadenstack server (``server_host_machine`` in
 * the cluster's config).
 *
 * Only that machine is checked: the cluster's models there may take together
 * the share ``faden tune`` keeps for models on it. The server checks it when a
 * model is saved, when its share or copies change and when it is started
 * (``drivers/ray/machine_caps.py``). Other machines are not checked. Nothing
 * restarts when this is saved.
 */
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";

import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Card from "@mui/material/Card";
import CardContent from "@mui/material/CardContent";
import Checkbox from "@mui/material/Checkbox";
import Stack from "@mui/material/Stack";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import Typography from "@mui/material/Typography";

import { inferenceApi, type InferenceEnvironment } from "~/api/inference";

export interface CapMachine {
  id: string;
  name: string;
}

interface MachineCapsCardProps {
  cluster: InferenceEnvironment | null;
  machines: CapMachine[];
  onSaved?: () => void;
}

function hostOf(cluster: InferenceEnvironment | null): string | null {
  const host = cluster?.config?.server_host_machine;
  return typeof host === "string" && host ? host : null;
}

export default function MachineCapsCard({ cluster, machines, onSaved }: MachineCapsCardProps) {
  const { t } = useTranslation();
  const [host, setHost] = useState<string | null>(() => hostOf(cluster));
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Follow the stored value until the operator starts editing.
  useEffect(() => {
    if (dirty) return;
    setHost(hostOf(cluster));
  }, [cluster, dirty]);

  if (cluster === null || machines.length === 0) return null;
  const id = cluster.id;

  function pick(next: string | null) {
    setHost(next);
    setDirty(true);
    setSaved(false);
  }

  async function save() {
    setSaving(true);
    setError(null);
    try {
      // The cluster's config is replaced as a whole: start from what it holds now.
      const env = await inferenceApi.getEnvironment(id);
      const config: Record<string, unknown> = { ...env.config };
      // Caps per machine are not offered; the server refuses a new one.
      delete config.machine_caps;
      if (host) config.server_host_machine = host;
      else delete config.server_host_machine;
      await inferenceApi.updateEnvironment(id, { config });
      setDirty(false);
      setSaved(true);
      onSaved?.();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : t("common.action_failed"));
    } finally {
      setSaving(false);
    }
  }

  return (
    <Card variant="outlined" data-testid="machine-caps">
      <CardContent>
        <Typography variant="subtitle2" sx={{ mb: 0.5 }}>
          {t("clusters.machine_caps.title")}
        </Typography>
        <Typography variant="body2" color="text.secondary">
          {t("clusters.machine_caps.detail")}
        </Typography>
        <Box sx={{ mt: 2, overflowX: "auto" }}>
          <Table size="small">
            <TableHead>
              <TableRow>
                <TableCell>{t("clusters.machine_caps.col_machine")}</TableCell>
                <TableCell>{t("clusters.machine_caps.col_server")}</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {machines.map((m) => (
                <TableRow key={m.id}>
                  <TableCell>{m.name}</TableCell>
                  <TableCell>
                    <Checkbox
                      checked={host === m.id}
                      onChange={(_, on) => pick(on ? m.id : null)}
                      inputProps={{ "aria-label": t("clusters.machine_caps.server_label", { machine: m.name }) }}
                    />
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </Box>
        <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
          {t("clusters.machine_caps.server_help")} {t("clusters.machine_caps.placement_note")}
        </Typography>
        <Stack direction="row" spacing={1} alignItems="center" sx={{ mt: 2 }}>
          <Button size="small" variant="outlined" onClick={() => void save()} disabled={!dirty || saving}>
            {t("clusters.machine_caps.save")}
          </Button>
          {saved && (
            <Typography variant="body2" color="text.secondary">
              {t("clusters.machine_caps.saved")}
            </Typography>
          )}
        </Stack>
        {error && (
          <Alert severity="error" sx={{ mt: 2 }}>
            {error}
          </Alert>
        )}
      </CardContent>
    </Card>
  );
}
