/**
 * The models in a Mac's own store, and deleting one. A copy stays on the Mac
 * when its deployment goes, so this is where an operator frees the disk.
 *
 * Deleting sends the Mac a command; the row goes once the Mac reports the
 * files gone, and a refusal (a worker still serves it) shows on the row. The
 * server refuses a model a deployment on this Mac still serves, and a Mac
 * whose agent cannot delete; the button only mirrors that.
 */
import DeleteOutlineIcon from "@mui/icons-material/DeleteOutline";
import Alert from "@mui/material/Alert";
import Chip from "@mui/material/Chip";
import IconButton from "@mui/material/IconButton";
import List from "@mui/material/List";
import ListItem from "@mui/material/ListItem";
import ListItemText from "@mui/material/ListItemText";
import Paper from "@mui/material/Paper";
import Stack from "@mui/material/Stack";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import { useCallback, useEffect, useState } from "react";
import { useTranslation } from "react-i18next";

import { nodesApi, type MachineModel, type MachineModels } from "~/api/nodes";
import { ConfirmDialog } from "~/components/ConfirmDialog";
import { formatBytes } from "~/lib/engine";
import { useCan } from "~/lib/useCan";

/** How often the list is read again while a delete is under way, and for how long. */
const POLL_MS = 4_000;
const POLL_LIMIT = 30;

function message(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

export function MacModelsSection({ nodeId }: { nodeId: string }) {
  const { t } = useTranslation();
  const can = useCan();
  const mayDelete = can("system.node_commands:manage");
  const [data, setData] = useState<MachineModels | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [target, setTarget] = useState<MachineModel | null>(null);
  const [busy, setBusy] = useState(false);
  /** Model id → its row's updated_at when the delete was sent: a change means the Mac answered. */
  const [pending, setPending] = useState<Record<string, string>>({});
  const [polls, setPolls] = useState(0);

  const load = useCallback(async () => {
    try {
      const next = await nodesApi.models(nodeId);
      setData(next);
      setError(null);
      setPending((before) => {
        const left: Record<string, string> = {};
        for (const [id, stamp] of Object.entries(before)) {
          const row = next.models.find((m) => m.model_id === id);
          if (row && row.updated_at === stamp) left[id] = stamp;
        }
        return left;
      });
    } catch (e) {
      setError(t("mac.models_load_failed", { error: message(e) }));
    }
  }, [nodeId, t]);

  useEffect(() => {
    void load();
  }, [load]);

  const waiting = Object.keys(pending).length > 0;
  useEffect(() => {
    if (!waiting) return;
    if (polls >= POLL_LIMIT) {
      setPending({});
      return;
    }
    const timer = setTimeout(() => {
      setPolls((n) => n + 1);
      void load();
    }, POLL_MS);
    return () => clearTimeout(timer);
  }, [waiting, polls, load]);

  async function remove() {
    if (!target) return;
    setBusy(true);
    try {
      await nodesApi.removeModel(nodeId, target.model_id);
      setPending((before) => ({ ...before, [target.model_id]: target.updated_at }));
      setPolls(0);
      setTarget(null);
    } catch (e) {
      setError(t("mac.models_delete_failed", { error: message(e) }));
      setTarget(null);
    } finally {
      setBusy(false);
    }
  }

  if (!data && !error) return null;

  return (
    <Paper variant="outlined" sx={{ px: 1.5, py: 1 }} data-testid="mac-models">
      <Typography variant="subtitle2">{t("mac.models_title")}</Typography>
      {error && (
        <Alert severity="error" sx={{ mt: 1 }}>
          {error}
        </Alert>
      )}
      {data && !data.removable && data.models.length > 0 && (
        <Alert severity="info" sx={{ mt: 1 }} data-testid="mac-models-not-removable">
          {t("mac.models_not_removable")}
        </Alert>
      )}
      {data && data.models.length === 0 && (
        <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5 }}>
          {t("mac.models_empty")}
        </Typography>
      )}
      {data && data.models.length > 0 && (
        <List dense disablePadding>
          {data.models.map((m) => {
            const deleting = m.model_id in pending;
            const label = t("mac.models_delete", { name: m.name });
            return (
              <ListItem
                key={m.model_id}
                disableGutters
                data-testid={`mac-model-${m.model_id}`}
                secondaryAction={
                  mayDelete && data.removable ? (
                    <Tooltip title={m.in_use ? t("mac.models_in_use") : label} arrow>
                      <span>
                        <IconButton
                          edge="end"
                          size="small"
                          aria-label={m.in_use ? `${label}. ${t("mac.models_in_use")}` : label}
                          disabled={m.in_use || deleting}
                          onClick={() => setTarget(m)}
                          data-testid={`mac-model-delete-${m.model_id}`}
                        >
                          <DeleteOutlineIcon fontSize="small" />
                        </IconButton>
                      </span>
                    </Tooltip>
                  ) : undefined
                }
              >
                <ListItemText
                  primary={
                    <Stack direction="row" spacing={1} alignItems="center" useFlexGap flexWrap="wrap">
                      <span>{m.name}</span>
                      {deleting && <Chip size="small" variant="outlined" label={t("mac.models_deleting")} />}
                      {!deleting && (m.status === "pending" || m.status === "syncing") && (
                        <Chip size="small" variant="outlined" label={t("mac.models_copying")} />
                      )}
                    </Stack>
                  }
                  secondary={[formatBytes(m.size_bytes), m.status_message].filter(Boolean).join(" · ")}
                />
              </ListItem>
            );
          })}
        </List>
      )}
      <ConfirmDialog
        open={target !== null}
        title={t("mac.models_delete_title", { name: target?.name ?? "" })}
        message={t("mac.models_delete_message")}
        confirmLabel={t("mac.models_delete_button")}
        confirmColor="error"
        loading={busy}
        onConfirm={() => void remove()}
        onClose={() => setTarget(null)}
      />
    </Paper>
  );
}
