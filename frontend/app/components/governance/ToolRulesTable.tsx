/**
 * Tool rules: deny a tool, ask before it runs, or allow it, by name, for every agent or one.
 * A matching deny wins, then ask first, whatever the priority. An allow lets a read or write tool run
 * without the tool mode's question; it never does so for a destructive or unclassified tool, and one for
 * every tool (*) is refused. Allow rules from before 0.7.5 were switched off on the upgrade: they are
 * listed so, and switching one on is the admin's choice.
 */
import { useTranslation } from "react-i18next";

import Alert from "@mui/material/Alert";
import Chip, { type ChipProps } from "@mui/material/Chip";
import FormControlLabel from "@mui/material/FormControlLabel";
import MenuItem from "@mui/material/MenuItem";
import Stack from "@mui/material/Stack";
import Switch from "@mui/material/Switch";
import TextField from "@mui/material/TextField";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";

import { governanceApi, type ToolRule, type ToolRuleAction, type ToolRuleFields } from "~/api/governance";
import type { ColumnDef } from "~/components/DataTable";

import { PatternRulesTable, type RuleFormProps } from "./PatternRulesTable";

/** What a rule can be made with. */
const ACTIONS: ToolRuleAction[] = ["deny", "approval_required", "allow"];
const ACTION_ORDER: Record<ToolRuleAction, number> = { deny: 0, approval_required: 1, allow: 2 };
const ACTION_COLOR: Record<ToolRuleAction, ChipProps["color"]> = {
  deny: "error",
  approval_required: "warning",
  allow: "success",
};

/** The characters an allow's pattern starts with before any *, at least (the server's `ALLOW_PREFIX_MIN`). */
const ALLOW_PREFIX_MIN = 3;
/** What every MCP tool's name starts with: `mcp.<server>.<tool>` (the server's `MCP_PREFIX`). */
const MCP_PREFIX = "mcp.";

/**
 * Why an allow's pattern spans too many tools, as the server refuses it; `null` when it names its tools.
 * `every_tool`: fewer than `ALLOW_PREFIX_MIN` characters before a * (`*`, `*_*`, `we*`). `every_server`: MCP
 * tools without the whole server name before a * (`mcp*`, `mcp.*`, `mcp.git*`), while `mcp.github.*` passes.
 */
const tooWide = (pattern: string): "every_tool" | "every_server" | null => {
  const trimmed = pattern.trim();
  if (!trimmed.includes("*")) return null;
  const fixed = trimmed.split("*", 1)[0];
  if (fixed.length < ALLOW_PREFIX_MIN) return "every_tool";
  const server = fixed.startsWith(MCP_PREFIX) ? fixed.slice(MCP_PREFIX.length) : null;
  return MCP_PREFIX.startsWith(fixed) || (server !== null && server.indexOf(".") <= 0) ? "every_server" : null;
};

const BLANK: ToolRuleFields = {
  name: "",
  tool_pattern: "",
  action: "deny",
  message: "",
  category: "tool_rule",
  priority: 100,
  enabled: true,
  agent_id: null,
};

const fieldsOf = ({
  name,
  tool_pattern,
  action,
  message,
  category,
  priority,
  enabled,
  agent_id,
}: ToolRule): ToolRuleFields => ({ name, tool_pattern, action, message, category, priority, enabled, agent_id });

const valid = (f: ToolRuleFields) =>
  !(f.action === "allow" && tooWide(f.tool_pattern) !== null) &&
  Boolean(f.name.trim() && f.tool_pattern.trim() && f.message.trim());

export function ToolRuleActionChip({ action }: { action: ToolRuleAction }) {
  const { t } = useTranslation();
  return <Chip size="small" color={ACTION_COLOR[action]} label={t(`governance.rules.action.${action}`)} />;
}

function ToolRuleForm({ value, onChange }: RuleFormProps<ToolRuleFields>) {
  const { t } = useTranslation();
  const set = <K extends keyof ToolRuleFields>(key: K, v: ToolRuleFields[K]) => onChange({ ...value, [key]: v });
  const allow = value.action === "allow";
  const wide = allow ? tooWide(value.tool_pattern) : null;
  return (
    <>
      <TextField label={t("governance.rules.name")} value={value.name} required autoFocus onChange={(e) => set("name", e.target.value)} />
      <TextField
        label={t("governance.pattern")}
        value={value.tool_pattern}
        required
        error={wide !== null}
        helperText={wide !== null ? t(`governance.rules.allow_${wide}`) : t("governance.pattern_help")}
        slotProps={{ htmlInput: { style: { fontFamily: "monospace" } } }}
        onChange={(e) => set("tool_pattern", e.target.value)}
      />
      <TextField
        select
        label={t("governance.rules.action_label")}
        value={value.action}
        helperText={allow ? t("governance.rules.allow_help") : undefined}
        onChange={(e) => set("action", e.target.value as ToolRuleAction)}
      >
        {ACTIONS.map((a) => (
          <MenuItem key={a} value={a}>
            {t(`governance.rules.action.${a}`)}
          </MenuItem>
        ))}
      </TextField>
      {allow && (
        <Alert severity="warning" data-testid="allow-open-world-note">
          {t("governance.rules.allow_open_world_note")}
        </Alert>
      )}
      <TextField
        label={t("governance.rules.agent")}
        value={value.agent_id ?? ""}
        helperText={t("governance.rules.agent_help")}
        slotProps={{ htmlInput: { style: { fontFamily: "monospace" } } }}
        onChange={(e) => set("agent_id", e.target.value.trim() ? e.target.value.trim() : null)}
      />
      <TextField
        label={t("governance.rules.message")}
        value={value.message}
        required
        multiline
        minRows={2}
        helperText={t("governance.rules.message_help")}
        onChange={(e) => set("message", e.target.value)}
      />
      <TextField label={t("governance.rules.category")} value={value.category} onChange={(e) => set("category", e.target.value)} />
      <TextField
        type="number"
        label={t("governance.priority")}
        value={value.priority}
        helperText={t("governance.rules.priority_help")}
        slotProps={{ htmlInput: { min: 0, max: 100000 } }}
        onChange={(e) => set("priority", Number(e.target.value))}
      />
      <FormControlLabel
        control={<Switch checked={value.enabled} onChange={(e) => set("enabled", e.target.checked)} />}
        label={t("governance.rules.enabled")}
      />
      {allow && !value.enabled && (
        <Typography variant="caption" color="text.secondary">
          {t("governance.rules.reenable_help")}
        </Typography>
      )}
    </>
  );
}

export function ToolRulesTable() {
  const { t } = useTranslation();
  const columns: ColumnDef<ToolRule>[] = [
    {
      key: "action",
      label: t("governance.rules.action_label"),
      sortable: true,
      sortValue: (r) => ACTION_ORDER[r.action],
      render: (r) => (
        <Stack direction="row" spacing={0.5} useFlexGap flexWrap="wrap">
          <ToolRuleActionChip action={r.action} />
        </Stack>
      ),
      minWidth: 130,
    },
    {
      key: "name",
      label: t("governance.rules.name"),
      searchValue: (r) => `${r.name} ${r.message}`,
      render: (r) => (
        <>
          <Typography variant="body2" fontWeight={600} sx={{ opacity: r.enabled ? 1 : 0.5 }}>
            {r.name}
          </Typography>
          <Typography variant="caption" color="text.secondary">
            {r.message}
          </Typography>
        </>
      ),
      minWidth: 240,
    },
    {
      key: "agent_id",
      label: t("governance.rules.agent"),
      sortable: true,
      sortValue: (r) => r.agent_id ?? "",
      render: (r) => (r.agent_id ? <code>{r.agent_id}</code> : t("governance.rules.every_agent")),
      minWidth: 120,
    },
    { key: "category", label: t("governance.rules.category"), render: (r) => r.category, minWidth: 110 },
    {
      key: "priority",
      label: t("governance.priority"),
      sortable: true,
      sortValue: (r) => r.priority,
      render: (r) => r.priority,
      align: "right",
    },
    {
      key: "enabled",
      label: t("governance.rules.enabled"),
      render: (r) => {
        if (r.enabled) return t("common.yes");
        if (r.disabled_reason === "legacy_allow") {
          return (
            <Tooltip title={t("governance.rules.legacy_allow_help")}>
              <Chip size="small" variant="outlined" color="warning" label={t("governance.rules.legacy_allow")} />
            </Tooltip>
          );
        }
        return <Chip size="small" variant="outlined" label={t("governance.rules.off")} />;
      },
    },
  ];

  return (
    <PatternRulesTable
      api={governanceApi.toolRules}
      columns={columns}
      blank={BLANK}
      fieldsOf={fieldsOf}
      Form={ToolRuleForm}
      valid={valid}
      text={{
        title: t("governance.rules.title"),
        description: t("governance.rules.description"),
        add: t("governance.rules.add"),
        createTitle: t("governance.rules.create_title"),
        editTitle: t("governance.rules.edit_title"),
        empty: t("governance.rules.empty"),
        removeTitle: t("governance.rules.remove_title"),
      }}
    />
  );
}
