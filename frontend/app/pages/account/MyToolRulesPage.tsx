/**
 * My tool rules (/my-tool-rules): a person's own rules, on an account page of their own.
 *
 * A rule asks first or switches a tool off, by name, for every agent or one. It only tightens what the
 * administrator set: there is no allow, and the server refuses one. An administrator's deny still wins.
 * The gateway holds a change at most 30 s later.
 */
import { useState } from "react";
import { useNavigate } from "react-router";
import { useTranslation } from "react-i18next";

import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import IconButton from "@mui/material/IconButton";
import MenuItem from "@mui/material/MenuItem";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import AddIcon from "@mui/icons-material/Add";
import ArrowBackIcon from "@mui/icons-material/ArrowBack";
import DeleteIcon from "@mui/icons-material/Delete";

import { myToolRulesApi, type MyToolRule, type MyToolRuleAction, type MyToolRuleFields } from "~/api/myToolRules";
import { ConfirmDialog } from "~/components/ConfirmDialog";
import { DataTable, type ColumnDef } from "~/components/DataTable";
import { FormDialog } from "~/components/FormDialog";
import { UserPageFrame } from "~/components/UserPageFrame";
import { useAction } from "~/lib/useAction";
import { useAsyncData } from "~/lib/useAsyncData";

const ACTIONS: MyToolRuleAction[] = ["approval_required", "deny"];
const BLANK: MyToolRuleFields = { tool_pattern: "", action: "approval_required", agent_id: null };

export default function MyToolRulesPage() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const rules = useAsyncData(myToolRulesApi.list, [], { initialValue: [] as MyToolRule[] });
  const [adding, setAdding] = useState<MyToolRuleFields | null>(null);
  const [removing, setRemoving] = useState<MyToolRule | null>(null);
  const save = useAction();
  const remove = useAction();
  const back = () => (window.history.length > 1 ? navigate(-1) : navigate("/chat"));
  const set = <K extends keyof MyToolRuleFields>(key: K, v: MyToolRuleFields[K]) =>
    setAdding((f) => (f ? { ...f, [key]: v } : f));

  const columns: ColumnDef<MyToolRule>[] = [
    {
      key: "tool_pattern",
      label: t("account.tool_rules.pattern"),
      sortable: true,
      sortValue: (r) => r.tool_pattern,
      searchValue: (r) => r.tool_pattern,
      render: (r) => <code>{r.tool_pattern}</code>,
      minWidth: 180,
    },
    {
      key: "action",
      label: t("account.tool_rules.action_label"),
      render: (r) => (
        <Chip
          size="small"
          color={r.action === "deny" ? "error" : "warning"}
          label={t(`account.tool_rules.action.${r.action}`)}
        />
      ),
    },
    {
      key: "agent_id",
      label: t("account.tool_rules.agent"),
      render: (r) => (r.agent_id ? <code>{r.agent_id}</code> : t("account.tool_rules.every_agent")),
    },
    {
      key: "actions",
      label: t("common.actions"),
      align: "right",
      hideable: false,
      render: (r) => (
        <Tooltip title={t("common.delete")}>
          <IconButton size="small" color="error" aria-label={t("common.delete")} onClick={() => setRemoving(r)}>
            <DeleteIcon fontSize="small" />
          </IconButton>
        </Tooltip>
      ),
    },
  ];

  return (
    <UserPageFrame>
      <Stack direction="row" alignItems="flex-start" spacing={1.5} sx={{ mb: 2 }}>
        <IconButton onClick={back} aria-label={t("account.tool_rules.back")}>
          <ArrowBackIcon />
        </IconButton>
        <Box sx={{ minWidth: 0 }}>
          <Typography variant="h5" component="h1">
            {t("account.tool_rules.title")}
          </Typography>
          <Typography variant="body2" color="text.secondary">
            {t("account.tool_rules.subtitle")}
          </Typography>
        </Box>
      </Stack>
      <Stack spacing={1.5}>
        <Alert severity="info" variant="outlined">
          {t("account.tool_rules.description")}
        </Alert>
        {remove.error && (
          <Alert severity="error" onClose={() => remove.setError(null)}>
            {remove.error}
          </Alert>
        )}
        <DataTable
          rows={rules.data}
          columns={columns}
          rowKey={(r) => r.id}
          loading={rules.loading}
          error={rules.error}
          onRefresh={() => void rules.refresh()}
          emptyMessage={t("account.tool_rules.empty")}
          toolbarActions={
            <Button variant="contained" size="small" startIcon={<AddIcon />} onClick={() => setAdding(BLANK)}>
              {t("account.tool_rules.add")}
            </Button>
          }
        />
      </Stack>

      <FormDialog
        open={adding !== null}
        title={t("account.tool_rules.create_title")}
        loading={save.busy}
        submitLabel={t("common.save")}
        cancelLabel={t("common.cancel")}
        submitDisabled={!adding || !adding.tool_pattern.trim()}
        onClose={() => {
          setAdding(null);
          save.setError(null);
        }}
        onSubmit={() => {
          if (!adding) return;
          const fields = adding;
          void save.run(() => myToolRulesApi.create(fields), async () => {
            setAdding(null);
            await rules.refresh(true);
          });
        }}
      >
        <Stack spacing={2} sx={{ mt: 1 }}>
          {save.error && <Alert severity="error">{save.error}</Alert>}
          {adding && (
            <>
              <TextField
                label={t("account.tool_rules.pattern")}
                value={adding.tool_pattern}
                required
                autoFocus
                helperText={t("account.tool_rules.pattern_help")}
                slotProps={{ htmlInput: { style: { fontFamily: "monospace" } } }}
                onChange={(e) => set("tool_pattern", e.target.value)}
              />
              <TextField
                select
                label={t("account.tool_rules.action_label")}
                value={adding.action}
                helperText={t("account.tool_rules.action_help")}
                onChange={(e) => set("action", e.target.value as MyToolRuleAction)}
              >
                {ACTIONS.map((a) => (
                  <MenuItem key={a} value={a}>
                    {t(`account.tool_rules.action.${a}`)}
                  </MenuItem>
                ))}
              </TextField>
              <TextField
                label={t("account.tool_rules.agent")}
                value={adding.agent_id ?? ""}
                helperText={t("account.tool_rules.agent_help")}
                slotProps={{ htmlInput: { style: { fontFamily: "monospace" } } }}
                onChange={(e) => set("agent_id", e.target.value.trim() ? e.target.value.trim() : null)}
              />
            </>
          )}
        </Stack>
      </FormDialog>

      <ConfirmDialog
        open={removing !== null}
        title={t("account.tool_rules.remove_title")}
        message={removing?.tool_pattern}
        confirmLabel={t("common.delete")}
        cancelLabel={t("common.cancel")}
        loading={remove.busy}
        onClose={() => setRemoving(null)}
        onConfirm={() =>
          void remove.run(
            () => myToolRulesApi.remove(removing!.id),
            async () => {
              setRemoving(null);
              await rules.refresh(true);
            },
          )
        }
      />
    </UserPageFrame>
  );
}
