/**
 * The SDKs' own tools the apps propose, per agent, with Accept. A proposal changes nothing: the gateway
 * classifies an SDK tool only once an admin accepted it for that agent, by its exact name.
 */
import { useState } from "react";
import { useTranslation } from "react-i18next";

import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import MenuItem from "@mui/material/MenuItem";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Tooltip from "@mui/material/Tooltip";

import {
  governanceApi,
  type SdkTool,
  type SdkToolAccept,
} from "~/api/governance";
import { DataTable, type ColumnDef } from "~/components/DataTable";
import { FormDialog } from "~/components/FormDialog";
import { ToolClassChip } from "~/components/ToolClassChip";
import { useAction } from "~/lib/useAction";
import { useAsyncData } from "~/lib/useAsyncData";

const CLASSES: SdkToolAccept["tool_class"][] = ["read", "write", "destructive"];
const RISK: Record<string, number> = {
  unknown: -1,
  read: 0,
  write: 1,
  destructive: 2,
};

function StatusChip({ status }: { status: SdkTool["status"] }) {
  const { t } = useTranslation();
  const color =
    status === "accepted"
      ? "success"
      : status === "changed"
        ? "warning"
        : "default";
  return (
    <Chip
      size="small"
      color={color}
      variant="outlined"
      label={t(`governance.classes.sdk_status_${status}`)}
    />
  );
}

/** What the admin accepts: the proposed class to start with (the admin decides), and the open-world mark. */
function acceptOf(tool: SdkTool): SdkToolAccept {
  const proposed =
    tool.declared_class === "unknown" ? "destructive" : tool.declared_class;
  return {
    agent_id: tool.agent_id,
    name: tool.name,
    tool_class: proposed,
    open_world: tool.declared_open_world,
  };
}

export function SdkToolProposals({ onAccepted }: { onAccepted?: () => void }) {
  const { t } = useTranslation();
  const tools = useAsyncData(governanceApi.sdkTools, [], {
    initialValue: [] as SdkTool[],
  });
  const [accepting, setAccepting] = useState<{
    tool: SdkTool;
    fields: SdkToolAccept;
  } | null>(null);
  const accept = useAction();

  const columns: ColumnDef<SdkTool>[] = [
    {
      key: "name",
      label: t("governance.classes.sdk_tool"),
      sortable: true,
      sortValue: (r) => r.name,
      searchValue: (r) => `${r.name} ${r.description ?? ""}`,
      render: (r) => <code>{r.name}</code>,
      minWidth: 160,
    },
    {
      key: "agent",
      label: t("governance.classes.agent"),
      sortable: true,
      sortValue: (r) => r.agent_id,
      searchValue: (r) => r.agent_id,
      render: (r) => <code>{r.agent_id}</code>,
    },
    {
      key: "declared_class",
      label: t("governance.classes.sdk_declared_class"),
      render: (r) => (
        <Stack direction="row" spacing={0.5} alignItems="center" useFlexGap flexWrap="wrap">
          {r.declared_class === "unknown" ? "—" : <ToolClassChip value={r.declared_class} />}
          {r.variants_disagree && (
            <Tooltip title={t("governance.classes.sdk_variants_disagree_help")}>
              <Chip size="small" variant="outlined" color="warning" label={t("governance.classes.sdk_variants_disagree")} />
            </Tooltip>
          )}
        </Stack>
      ),
    },
    {
      key: "declared_by",
      label: t("governance.classes.sdk_declared_by"),
      render: (r) => r.declared_by.join(", "),
    },
    {
      key: "status",
      label: t("governance.classes.sdk_status"),
      sortable: true,
      sortValue: (r) => r.status,
      render: (r) => <StatusChip status={r.status} />,
    },
    {
      key: "actions",
      label: t("common.actions"),
      align: "right",
      hideable: false,
      render: (r) => {
        if (!r.declared) return null;
        if (!r.acceptable) {
          return (
            <Tooltip title={t("governance.classes.sdk_not_acceptable_help")}>
              <Chip size="small" variant="outlined" label={t("governance.classes.sdk_not_acceptable")} />
            </Tooltip>
          );
        }
        return (
          <Button
            size="small"
            onClick={() => setAccepting({ tool: r, fields: acceptOf(r) })}
          >
            {t("governance.classes.sdk_accept")}
          </Button>
        );
      },
    },
  ];

  const close = () => {
    setAccepting(null);
    accept.setError(null);
  };
  const lower =
    accepting !== null &&
    RISK[accepting.fields.tool_class] < RISK[accepting.tool.declared_class];

  return (
    <Stack spacing={1.5}>
      <Alert severity="info" variant="outlined">
        {t("governance.classes.sdk_description")}
      </Alert>
      <DataTable
        title={t("governance.classes.sdk_title")}
        rows={tools.data}
        columns={columns}
        rowKey={(r) => `${r.agent_id}/${r.name}`}
        loading={tools.loading}
        error={tools.error}
        onRefresh={() => void tools.refresh()}
        emptyMessage={t("governance.classes.sdk_empty")}
      />
      <FormDialog
        open={accepting !== null}
        title={t("governance.classes.sdk_accept_title")}
        loading={accept.busy}
        submitLabel={t("governance.classes.sdk_accept")}
        cancelLabel={t("common.cancel")}
        onClose={close}
        onSubmit={() => {
          if (!accepting) return;
          void accept.run(
            () => governanceApi.acceptSdkTool(accepting.fields),
            async () => {
              setAccepting(null);
              await tools.refresh(true);
              onAccepted?.();
            },
          );
        }}
      >
        <Stack spacing={2} sx={{ mt: 1 }}>
          {accept.error && <Alert severity="error">{accept.error}</Alert>}
          {accepting && (
            <>
              <code>{accepting.tool.name}</code>
              <TextField
                select
                label={t("governance.classes.class")}
                value={accepting.fields.tool_class}
                helperText={t("governance.classes.sdk_accept_help")}
                onChange={(e) =>
                  setAccepting({
                    ...accepting,
                    fields: {
                      ...accepting.fields,
                      tool_class: e.target.value as SdkToolAccept["tool_class"],
                    },
                  })
                }
              >
                {CLASSES.map((c) => (
                  <MenuItem key={c} value={c}>
                    {t(`tools.class.${c}`)}
                  </MenuItem>
                ))}
              </TextField>
              {lower && (
                <Alert severity="warning">
                  {t("governance.classes.sdk_lower_warning")}
                </Alert>
              )}
            </>
          )}
        </Stack>
      </FormDialog>
    </Stack>
  );
}
