import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import type {
  NodeProfile,
  NodeProfileCreatePayload,
  NodeProfileUpdatePayload,
} from "~/api/nodes";
import { FormDialog } from "~/components/FormDialog";
import {
  PACKAGE_MANAGERS,
  REBOOT_POLICIES,
  UPGRADE_COMMANDS,
  type UpdateSettings,
  readUpdateSettings,
  rebootPolicyLabel,
  writeUpdateSettings,
} from "~/pages/admin/nodes/nodeProfileUpdates";

import Checkbox from "@mui/material/Checkbox";
import FormControlLabel from "@mui/material/FormControlLabel";
import MenuItem from "@mui/material/MenuItem";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

/* ── main dialog component ───────────────────────────────────────────── */

interface Props {
  open: boolean;
  onClose: () => void;
  onSave: (
    payload: NodeProfileCreatePayload | NodeProfileUpdatePayload,
  ) => Promise<void>;
  profile?: NodeProfile | null;
}

/**
 * A profile's name and its update settings. Only those reach a machine; the profile's other
 * sections are neither shown nor sent, so a saved profile keeps them as they are.
 */
export default function NodeProfileFormDialog({
  open,
  onClose,
  onSave,
  profile,
}: Props) {
  const { t } = useTranslation();
  const isEdit = !!profile;

  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [isDefault, setIsDefault] = useState(false);
  const [updates, setUpdates] = useState<UpdateSettings>(readUpdateSettings({}));
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (!open) return;
    setName(profile?.name ?? "");
    setDescription(profile?.description ?? "");
    setIsDefault(profile?.is_default ?? false);
    setUpdates(readUpdateSettings(profile?.update_config));
  }, [open, profile]);

  function set<K extends keyof UpdateSettings>(key: K, value: UpdateSettings[K]) {
    setUpdates((prev) => ({ ...prev, [key]: value }));
  }

  async function handleSubmit() {
    if (!name.trim()) return;
    setSaving(true);
    try {
      await onSave({
        name: name.trim(),
        description: description.trim() || null,
        is_default: isDefault,
        update_config: writeUpdateSettings(profile?.update_config, updates),
      });
    } finally {
      setSaving(false);
    }
  }

  return (
    <FormDialog
      open={open}
      title={
        isEdit ? t("node_profiles.edit_title") : t("node_profiles.create_title")
      }
      loading={saving}
      submitLabel={isEdit ? t("common.save") : t("common.create")}
      submitDisabled={!name.trim()}
      onSubmit={() => void handleSubmit()}
      onClose={onClose}
      maxWidth="sm"
    >
      <Stack spacing={2} sx={{ mt: 1 }}>
        <TextField
          label={t("node_profiles.name")}
          value={name}
          onChange={(e) => setName(e.target.value)}
          fullWidth
          required
          autoFocus
        />
        <TextField
          label={t("node_profiles.description")}
          value={description}
          onChange={(e) => setDescription(e.target.value)}
          fullWidth
          multiline
          minRows={2}
        />
        <FormControlLabel
          control={
            <Checkbox
              checked={isDefault}
              onChange={(e) => setIsDefault(e.target.checked)}
            />
          }
          label={t("node_profiles.is_default")}
        />

        <Stack spacing={0.5} sx={{ pt: 1 }}>
          <Typography variant="subtitle2">
            {t("node_profiles.updates_title")}
          </Typography>
          <Typography variant="body2" color="text.secondary">
            {t("node_profiles.updates_help")}
          </Typography>
        </Stack>
        <TextField
          select
          label={t("node_profiles.package_manager")}
          value={updates.package_manager}
          onChange={(e) =>
            set("package_manager", e.target.value as UpdateSettings["package_manager"])
          }
          fullWidth
        >
          {PACKAGE_MANAGERS.map((mgr) => (
            <MenuItem key={mgr} value={mgr}>
              {mgr === "auto" ? t("node_profiles.package_manager_auto") : mgr}
            </MenuItem>
          ))}
        </TextField>
        <TextField
          select
          label={t("node_profiles.upgrade_command")}
          value={updates.upgrade_command}
          onChange={(e) =>
            set("upgrade_command", e.target.value as UpdateSettings["upgrade_command"])
          }
          fullWidth
        >
          {UPGRADE_COMMANDS.map((cmd) => (
            <MenuItem key={cmd} value={cmd}>
              {t(
                cmd === "dist-upgrade"
                  ? "node_profiles.upgrade_dist"
                  : "node_profiles.upgrade_upgrade",
              )}
            </MenuItem>
          ))}
        </TextField>
        <TextField
          select
          label={t("node_profiles.reboot_policy")}
          value={updates.reboot_policy}
          onChange={(e) =>
            set("reboot_policy", e.target.value as UpdateSettings["reboot_policy"])
          }
          helperText={t("node_profiles.reboot_help")}
          fullWidth
        >
          {REBOOT_POLICIES.map((policy) => (
            <MenuItem key={policy} value={policy}>
              {t(rebootPolicyLabel(policy))}
            </MenuItem>
          ))}
        </TextField>
        <FormControlLabel
          control={
            <Checkbox
              checked={updates.firmware_enabled}
              onChange={(e) => set("firmware_enabled", e.target.checked)}
            />
          }
          label={t("node_profiles.firmware_enabled")}
        />
      </Stack>
    </FormDialog>
  );
}
