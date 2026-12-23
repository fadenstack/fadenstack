/**
 * How much of each machine's accelerator memory this cluster's models may take
 * together (``machine_caps`` and ``server_host_machine`` in the cluster's
 * config).
 *
 * The server checks a cap when a model is saved, when its share or copies
 * change and when it is started (``drivers/ray/machine_caps.py``). The machine
 * marked as the server's host takes the share ``faden tune`` keeps for models
 * there, unless it has a cap of its own. Nothing restarts when this is saved.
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
import TextField from "@mui/material/TextField";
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

/** A cap as the operator types it, in percent; "" is no cap. */
type Draft = Record<string, string>;

function draftOf(cluster: InferenceEnvironment | null): Draft {
  const caps = (cluster?.config?.machine_caps ?? {}) as Record<string, unknown>;
  const draft: Draft = {};
  for (const [id, share] of Object.entries(caps)) {
    if (typeof share === "number") draft[id] = String(Math.round(share * 100));
  }
  return draft;
}

function hostOf(cluster: InferenceEnvironment | null): string | null {
  const host = cluster?.config?.server_host_machine;
  return typeof host === "string" && host ? host : null;
}

/** The percent typed, as a share (0.7), or null when it is not a whole number from 1 to 100. */
function shareOf(text: string): number | null {
  if (!/^\d{1,3}$/.test(text.trim())) return null;
  const pct = Number(text.trim());
  return pct >= 1 && pct <= 100 ? pct / 100 : null;
}

export default function MachineCapsCard({ cluster, machines, onSaved }: MachineCapsCardProps) {
  const { t } = useTranslation();
  const [draft, setDraft] = useState<Draft>(() => draftOf(cluster));
  const [host, setHost] = useState<string | null>(() => hostOf(cluster));
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Follow the stored values until the operator starts editing.
  useEffect(() => {
    if (dirty) return;
    setDraft(draftOf(cluster));
    setHost(hostOf(cluster));
  }, [cluster, dirty]);

  if (cluster === null || machines.length === 0) return null;
  const id = cluster.id;
  const invalid = machines.filter((m) => (draft[m.id] ?? "").trim() !== "" && shareOf(draft[m.id]) === null);

  function edit(next: () => void) {
    next();
    setDirty(true);
    setSaved(false);
  }

  async function save() {
    setSaving(true);
    setError(null);
    try {
      const caps: Record<string, number> = {};
      for (const m of machines) {
        const share = shareOf(draft[m.id] ?? "");
        if (share !== null) caps[m.id] = share;
      }
      // The cluster's config is replaced as a whole: start from what it holds now.
      const env = await inferenceApi.getEnvironment(id);
      const config: Record<string, unknown> = { ...env.config, machine_caps: caps };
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
                <TableCell>{t("clusters.machine_caps.col_cap")}</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {machines.map((m) => {
                const bad = invalid.some((b) => b.id === m.id);
                return (
                  <TableRow key={m.id}>
                    <TableCell>{m.name}</TableCell>
                    <TableCell>
                      <Checkbox
                        checked={host === m.id}
                        onChange={(_, on) => edit(() => setHost(on ? m.id : null))}
                        inputProps={{ "aria-label": t("clusters.machine_caps.server_label", { machine: m.name }) }}
                      />
                    </TableCell>
                    <TableCell>
                      <TextField
                        size="small"
                        value={draft[m.id] ?? ""}
                        onChange={(e) => edit(() => setDraft({ ...draft, [m.id]: e.target.value }))}
                        error={bad}
                        placeholder={host === m.id ? t("clusters.machine_caps.from_tune") : t("clusters.machine_caps.none")}
                        inputProps={{
                          inputMode: "numeric",
                          "aria-label": t("clusters.machine_caps.cap_label", { machine: m.name }),
                        }}
                        sx={{ width: 140 }}
                      />
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </Box>
        <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
          {t("clusters.machine_caps.server_help")} {t("clusters.machine_caps.placement_note")}
        </Typography>
        {invalid.length > 0 && (
          <Alert severity="warning" sx={{ mt: 2 }}>
            {t("clusters.machine_caps.invalid")}
          </Alert>
        )}
        <Stack direction="row" spacing={1} alignItems="center" sx={{ mt: 2 }}>
          <Button
            size="small"
            variant="outlined"
            onClick={() => void save()}
            disabled={!dirty || saving || invalid.length > 0}
          >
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
