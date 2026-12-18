/**
 * People: their roles, the groups they belong to, and the group their usage is counted under.
 *
 * Roles and groups are picked as chips from a search list. A group gives its members its roles; the usage
 * group only says where a person's usage is counted, gives no rights and need not be one of their groups.
 * The row keeps its most used actions in sight and the rest in a menu, so nothing is cut off on a narrow
 * screen.
 */
import { useMemo, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { adminGroups, adminUsers, hasDeveloperMode, type AdminUser, type Group, type RbacRole } from "~/api/admin";
import { ChipPicker } from "~/components/ChipPicker";
import { DataTable, type ColumnDef } from "~/components/DataTable";
import { ConfirmDialog } from "~/components/ConfirmDialog";
import { RolePermissions } from "~/components/RolePermissions";
import { UserApiTokensDialog } from "./UserApiTokensDialog";
import { UserSignInsDialog } from "./UserSignInsDialog";
import { FormDialog } from "~/components/FormDialog";
import { DeveloperModeDialog } from "~/components/users/DeveloperModeDialog";
import { ResetLinkDialog } from "~/components/users/ResetLinkDialog";
import { RightsDialog } from "~/components/users/RightsDialog";
import { formatDateTime } from "~/lib/dates";
import { MIN_PASSWORD_LENGTH } from "~/lib/password";
import { groupOptions, roleOptions } from "~/lib/pickerOptions";
import { roleLabel } from "~/lib/roleLabels";
import { asTree, type TreeRow } from "~/lib/teamTree";
import { useAsyncData } from "~/lib/useAsyncData";

import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Divider from "@mui/material/Divider";
import FormControlLabel from "@mui/material/FormControlLabel";
import IconButton from "@mui/material/IconButton";
import ListItemIcon from "@mui/material/ListItemIcon";
import ListItemText from "@mui/material/ListItemText";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";
import Stack from "@mui/material/Stack";
import Switch from "@mui/material/Switch";
import TextField from "@mui/material/TextField";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";

import AddIcon from "@mui/icons-material/Add";
import AdminPanelSettingsIcon from "@mui/icons-material/AdminPanelSettings";
import CodeIcon from "@mui/icons-material/Code";
import DeleteOutlineIcon from "@mui/icons-material/DeleteOutline";
import EditOutlinedIcon from "@mui/icons-material/EditOutlined";
import HowToRegIcon from "@mui/icons-material/HowToReg";
import KeyIcon from "@mui/icons-material/Key";
import LinkIcon from "@mui/icons-material/Link";
import LockResetIcon from "@mui/icons-material/LockReset";
import MoreVertIcon from "@mui/icons-material/MoreVert";
import PersonOffIcon from "@mui/icons-material/PersonOff";

/** The groups offered as a usage group: the active ones as a tree, and an archived one only while it is the current choice. */
function usageGroupChoices(groups: Group[], current: string, lang: string): TreeRow<Group>[] {
  return asTree(groups.filter((g) => !g.archived_at || g.id === current), lang);
}

/** A titled part of a dialog. */
function Section({ id, title, children }: { id: string; title: string; children: ReactNode }) {
  return (
    <Stack component="section" spacing={1.5} aria-labelledby={id}>
      <Typography id={id} variant="subtitle2" component="h3">
        {title}
      </Typography>
      {children}
    </Stack>
  );
}

/** The usage group select of the edit and create dialogs. */
function UsageGroupField({
  groups,
  value,
  onChange,
  disabled,
}: {
  groups: Group[];
  value: string;
  onChange: (id: string) => void;
  disabled: boolean;
}) {
  const { t, i18n } = useTranslation();
  return (
    <TextField
      select
      fullWidth
      size="small"
      label={t("users.usage_group")}
      value={value}
      onChange={(e) => onChange(e.target.value)}
      helperText={t("users.usage_group_help")}
      disabled={disabled}
    >
      <MenuItem value="">{t("users.usage_group_none")}</MenuItem>
      {/* Any level of the tree; an archived group cannot be one (it stays listed, unpickable, only while it
          still is this person's). */}
      {usageGroupChoices(groups, value, i18n.language).map(({ team, depth }) => (
        <MenuItem key={team.id} value={team.id} disabled={Boolean(team.archived_at)} sx={{ pl: 2 + (depth - 1) * 2 }}>
          {team.archived_at ? t("groups.tree.archived_name", { name: team.name }) : team.name}
        </MenuItem>
      ))}
    </TextField>
  );
}

/** Join and leave groups so that the person is in exactly `wanted`. */
async function syncGroups(userId: string, current: string[], wanted: string[]): Promise<void> {
  const have = new Set(current);
  const want = new Set(wanted);
  for (const id of wanted) if (!have.has(id)) await adminGroups.addMembers(id, [userId]);
  for (const id of current) if (!want.has(id)) await adminGroups.removeMember(id, userId);
}

export default function UsersPage() {
  const { t, i18n } = useTranslation();

  // ── Data loading via useAsyncData ──
  const {
    data: { users, roles, groups },
    loading,
    error,
    refresh: load,
    setError,
  } = useAsyncData(
    async () => {
      const [allUsers, allRoles, allGroups] = await Promise.all([
        adminUsers.list(),
        adminUsers.listRoles(),
        adminGroups.list(),
      ]);
      return { users: allUsers, roles: allRoles, groups: allGroups };
    },
    [],
    { initialValue: { users: [] as AdminUser[], roles: [] as RbacRole[], groups: [] as Group[] } },
  );

  const [editing, setEditing] = useState<AdminUser | null>(null);
  const [menu, setMenu] = useState<{ anchor: HTMLElement; user: AdminUser } | null>(null);
  const [developerModeOf, setDeveloperModeOf] = useState<AdminUser | null>(null);
  const [suspendTarget, setSuspendTarget] = useState<AdminUser | null>(null);
  const [tokensOf, setTokensOf] = useState<AdminUser | null>(null);
  const [signInsOf, setSignInsOf] = useState<AdminUser | null>(null);
  const [rightsOf, setRightsOf] = useState<AdminUser | null>(null);
  const [resetLinkOf, setResetLinkOf] = useState<AdminUser | null>(null);
  const [suspending, setSuspending] = useState(false);
  const [selectedRoleIds, setSelectedRoleIds] = useState<string[]>([]);
  const [selectedGroupIds, setSelectedGroupIds] = useState<string[]>([]);
  const [selectedUsageGroupId, setSelectedUsageGroupId] = useState<string>("");
  const [saving, setSaving] = useState(false);
  const [dialogError, setDialogError] = useState<string | null>(null);

  // Create user dialog
  const [createOpen, setCreateOpen] = useState(false);
  const [newEmail, setNewEmail] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [newSuperuser, setNewSuperuser] = useState(false);
  const [newRoleIds, setNewRoleIds] = useState<string[]>([]);
  const [newGroupIds, setNewGroupIds] = useState<string[]>([]);
  const [newUsageGroupId, setNewUsageGroupId] = useState("");
  const [creating, setCreating] = useState(false);

  // Delete user dialog
  const [deleteTarget, setDeleteTarget] = useState<AdminUser | null>(null);
  const [deleting, setDeleting] = useState(false);

  const rolesById = useMemo(() => new Map(roles.map((r) => [r.id, r])), [roles]);
  const picked = (ids: string[]) => ids.map((id) => rolesById.get(id)).filter((r): r is RbacRole => Boolean(r));
  const roleChoices = useMemo(() => roleOptions(roles, t), [roles, t]);
  const editGroupChoices = useMemo(
    () => groupOptions(groups, new Set(editing?.teams.map((g) => g.id) ?? []), i18n.language, t),
    [groups, editing, i18n.language, t],
  );
  const newGroupChoices = useMemo(() => groupOptions(groups, new Set(), i18n.language, t), [groups, i18n.language, t]);

  function openEdit(user: AdminUser) {
    setEditing(user);
    setDialogError(null);
    setSelectedRoleIds(user.roles.map((role) => role.id));
    setSelectedGroupIds(user.teams.map((team) => team.id));
    setSelectedUsageGroupId(user.usage_group_id ?? "");
  }

  async function saveUser() {
    if (!editing) return;
    setSaving(true);
    setDialogError(null);
    try {
      await adminUsers.setUserRoles(editing.id, selectedRoleIds);
    } catch (err: unknown) {
      setDialogError(err instanceof Error ? err.message : t("users.failed_update_roles"));
      setSaving(false);
      return;
    }
    try {
      await syncGroups(editing.id, editing.teams.map((team) => team.id), selectedGroupIds);
    } catch (err: unknown) {
      setDialogError(err instanceof Error ? err.message : t("users.failed_update_groups"));
      setSaving(false);
      void load();
      return;
    }
    try {
      const nextGroup = selectedUsageGroupId || null;
      if (nextGroup !== (editing.usage_group_id ?? null)) {
        await adminUsers.setUsageGroup(editing.id, nextGroup);
      }
      setEditing(null);
      await load();
    } catch (err: unknown) {
      setDialogError(err instanceof Error ? err.message : t("users.failed_update_usage_group"));
    } finally {
      setSaving(false);
    }
  }

  function openCreate() {
    setNewEmail("");
    setNewPassword("");
    setNewSuperuser(false);
    setNewRoleIds([]);
    setNewGroupIds([]);
    setNewUsageGroupId("");
    setDialogError(null);
    setCreateOpen(true);
  }

  async function handleCreate() {
    setCreating(true);
    setDialogError(null);
    let created: AdminUser;
    try {
      created = await adminUsers.createUser({
        email: newEmail,
        password: newPassword,
        is_superuser: newSuperuser,
        role_ids: newRoleIds,
      });
    } catch (err: unknown) {
      setDialogError(err instanceof Error ? err.message : t("users.failed_create"));
      setCreating(false);
      return;
    }
    // The account exists from here: a failure below leaves it, and says what is missing.
    try {
      await syncGroups(created.id, [], newGroupIds);
      if (newUsageGroupId) await adminUsers.setUsageGroup(created.id, newUsageGroupId);
      setCreateOpen(false);
    } catch (err: unknown) {
      setCreateOpen(false);
      setError(t("users.created_partly", { email: created.email, reason: err instanceof Error ? err.message : "" }));
    } finally {
      setCreating(false);
      await load();
    }
  }

  async function setActive(target: AdminUser, active: boolean) {
    setSuspending(true);
    setError(null);
    try {
      await adminUsers.setActive(target.id, active);
      setSuspendTarget(null);
      await load();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : t("users.suspend.failed"));
    } finally {
      setSuspending(false);
    }
  }

  async function confirmDelete() {
    if (!deleteTarget) return;
    setDeleting(true);
    setError(null);
    try {
      await adminUsers.deleteUser(deleteTarget.id);
      setDeleteTarget(null);
      await load();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : t("users.failed_delete"));
    } finally {
      setDeleting(false);
    }
  }

  /** Close the row menu, then act on its person. */
  function fromMenu(action: (user: AdminUser) => void) {
    return () => {
      const user = menu?.user;
      setMenu(null);
      if (user) action(user);
    };
  }

  const columns: ColumnDef<AdminUser>[] = [
    {
      key: "email",
      label: t("users.user"),
      sortable: true,
      sortValue: (u) => u.email,
      searchValue: (u) => `${u.email} ${u.id}`,
      render: (u) => (
        <>
          <Typography fontWeight={600}>{u.email}</Typography>
          <Typography
            variant="caption"
            color="text.secondary"
            fontFamily="monospace"
            title={u.id}
            sx={{ display: "block", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
          >
            {u.id}
          </Typography>
        </>
      ),
      minWidth: 240,
    },
    {
      key: "flags",
      label: t("users.flags"),
      searchValue: (u) => `${u.is_active} ${u.is_superuser} ${u.is_verified} ${hasDeveloperMode(u) ? "developer" : ""}`,
      render: (u) => (
        <Stack direction="row" spacing={0.8} flexWrap="wrap" useFlexGap>
          {u.is_superuser && <Chip size="small" color="warning" label={t("users.superuser")} />}
          {u.is_active ? (
            <Chip size="small" color="success" label={t("common.active")} />
          ) : (
            <Chip size="small" color="default" label={t("common.inactive")} />
          )}
          {u.is_verified ? (
            <Chip size="small" color="info" label={t("users.verified")} />
          ) : (
            <Chip size="small" color="default" label={t("users.unverified")} />
          )}
          {hasDeveloperMode(u) && (
            <Chip
              size="small"
              color="secondary"
              variant="outlined"
              icon={<CodeIcon />}
              label={t("users.developer_mode.chip")}
              title={
                u.developer_mode_until
                  ? t("users.developer_mode.chip_until", { until: formatDateTime(u.developer_mode_until) })
                  : undefined
              }
            />
          )}
        </Stack>
      ),
      minWidth: 200,
    },
    {
      key: "roles",
      label: t("users.roles"),
      searchValue: (u) => u.roles.map((r) => `${r.name} ${roleLabel(r.name, t)}`).join(" "),
      render: (u) => (
        <Stack direction="row" spacing={0.8} flexWrap="wrap" useFlexGap>
          {u.roles.length ? (
            u.roles.map((r) => <Chip key={r.id} size="small" label={roleLabel(r.name, t)} />)
          ) : (
            <Typography variant="body2" color="text.secondary">{t("users.no_roles")}</Typography>
          )}
        </Stack>
      ),
      minWidth: 180,
    },
    {
      key: "groups",
      label: t("users.groups"),
      searchValue: (u) => u.teams.map((g) => g.name).join(" "),
      render: (u) => (
        <Stack direction="row" spacing={0.8} flexWrap="wrap" useFlexGap data-user-groups={u.id}>
          {u.teams.length ? (
            u.teams.map((g) => (
              <Chip
                key={g.id}
                size="small"
                variant="outlined"
                label={g.archived ? t("groups.tree.archived_name", { name: g.name }) : g.name}
              />
            ))
          ) : (
            <Typography variant="body2" color="text.secondary">{t("users.no_groups")}</Typography>
          )}
        </Stack>
      ),
      minWidth: 180,
    },
    {
      key: "usage_group",
      label: t("users.usage_group"),
      sortable: true,
      sortValue: (u) => u.usage_group_name ?? "",
      searchValue: (u) => u.usage_group_name ?? "",
      render: (u) =>
        u.usage_group_name ? (
          <Typography variant="body2">{u.usage_group_name}</Typography>
        ) : (
          <Typography variant="body2" color="text.secondary">{t("users.usage_group_none")}</Typography>
        ),
      minWidth: 150,
    },
    {
      key: "permissions",
      label: t("users.permissions"),
      sortable: true,
      sortValue: (u) => u.permissions.length,
      searchValue: (u) => u.permissions.map((p) => `${p.resource}:${p.action}`).join(" "),
      render: (u) => <Typography>{u.permissions.length}</Typography>,
      minWidth: 110,
    },
    {
      key: "actions",
      label: t("common.actions"),
      align: "right",
      hideable: false,
      render: (u) => (
        <Stack direction="row" spacing={0.5} justifyContent="flex-end">
          <Tooltip title={t("users.edit")}>
            <IconButton size="small" aria-label={t("users.edit")} data-user-edit={u.id} onClick={() => openEdit(u)}>
              <EditOutlinedIcon fontSize="small" />
            </IconButton>
          </Tooltip>
          <Tooltip title={t("users.rights.action")}>
            <IconButton
              size="small"
              aria-label={t("users.rights.action")}
              data-user-rights={u.id}
              onClick={() => setRightsOf(u)}
            >
              <AdminPanelSettingsIcon fontSize="small" />
            </IconButton>
          </Tooltip>
          <Tooltip title={t("users.more_actions")}>
            <IconButton
              size="small"
              aria-label={t("users.more_actions")}
              aria-haspopup="menu"
              data-user-more={u.id}
              onClick={(e) => setMenu({ anchor: e.currentTarget, user: u })}
            >
              <MoreVertIcon fontSize="small" />
            </IconButton>
          </Tooltip>
        </Stack>
      ),
      minWidth: 120,
    },
  ];

  const menuUser = menu?.user;

  return (
    <>
      {error && (
        <Alert severity="error" sx={{ mb: 2 }} onClose={() => setError(null)}>
          {error}
        </Alert>
      )}

      <DataTable
        title={t("users.title")}
        rows={users}
        columns={columns}
        rowKey={(u) => u.id}
        loading={loading}
        onRefresh={load}
        emptyMessage={t("users.empty")}
        searchPlaceholder={t("users.search_placeholder")}
        toolbarActions={
          <Button
            variant="contained"
            startIcon={<AddIcon />}
            onClick={openCreate}
            size="small"
            data-tour-id="users.create"
          >
            {t("users.create")}
          </Button>
        }
      />

      {/* ── The row's other actions ── */}
      <Menu anchorEl={menu?.anchor} open={Boolean(menu)} onClose={() => setMenu(null)}>
        <MenuItem data-user-developer-mode={menuUser?.id} onClick={fromMenu(setDeveloperModeOf)}>
          <ListItemIcon><CodeIcon fontSize="small" /></ListItemIcon>
          <ListItemText>{t("users.developer_mode.title")}</ListItemText>
        </MenuItem>
        <MenuItem data-user-tokens={menuUser?.id} onClick={fromMenu(setTokensOf)}>
          <ListItemIcon><KeyIcon fontSize="small" /></ListItemIcon>
          <ListItemText>{t("users.tokens.action")}</ListItemText>
        </MenuItem>
        <MenuItem data-user-sign-ins={menuUser?.id} onClick={fromMenu(setSignInsOf)}>
          <ListItemIcon><LinkIcon fontSize="small" /></ListItemIcon>
          <ListItemText>{t("sign_ins.action")}</ListItemText>
        </MenuItem>
        {menuUser?.is_active && (
          <MenuItem data-user-reset-link={menuUser.id} onClick={fromMenu(setResetLinkOf)}>
            <ListItemIcon><LockResetIcon fontSize="small" /></ListItemIcon>
            <ListItemText>{t("users.reset_link.action")}</ListItemText>
          </MenuItem>
        )}
        {menuUser?.is_active ? (
          <MenuItem data-user-suspend={menuUser.id} onClick={fromMenu(setSuspendTarget)}>
            <ListItemIcon><PersonOffIcon fontSize="small" /></ListItemIcon>
            <ListItemText>{t("users.suspend.action")}</ListItemText>
          </MenuItem>
        ) : (
          <MenuItem
            data-user-reactivate={menuUser?.id}
            disabled={suspending}
            onClick={fromMenu((user) => void setActive(user, true))}
          >
            <ListItemIcon><HowToRegIcon fontSize="small" color="success" /></ListItemIcon>
            <ListItemText>{t("users.suspend.reactivate")}</ListItemText>
          </MenuItem>
        )}
        <Divider />
        <MenuItem data-user-delete={menuUser?.id} onClick={fromMenu(setDeleteTarget)} sx={{ color: "error.main" }}>
          <ListItemIcon><DeleteOutlineIcon fontSize="small" color="error" /></ListItemIcon>
          <ListItemText>{t("common.delete")}</ListItemText>
        </MenuItem>
      </Menu>

      {/* ── Edit dialog: roles, groups, usage group ── */}
      <FormDialog
        open={!!editing}
        title={t("users.edit_title", { email: editing?.email ?? "" })}
        loading={saving}
        submitLabel={t("common.save")}
        cancelLabel={t("common.cancel")}
        onSubmit={saveUser}
        onClose={() => setEditing(null)}
      >
        <Stack spacing={3} sx={{ mt: 1 }}>
          <Section id="user-edit-roles" title={t("users.roles")}>
            <ChipPicker
              name="user-roles"
              label={t("users.roles")}
              options={roleChoices}
              value={selectedRoleIds}
              onChange={setSelectedRoleIds}
              placeholder={t("users.pick_role")}
              helperText={roles.length ? t("users.roles_help") : t("users.no_roles_available")}
              noOptionsText={t("users.no_more_roles")}
              disabled={saving}
            />
            <RolePermissions roles={picked(selectedRoleIds)} />
          </Section>
          <Section id="user-edit-groups" title={t("users.groups")}>
            <ChipPicker
              name="user-groups"
              label={t("users.groups")}
              options={editGroupChoices}
              value={selectedGroupIds}
              onChange={setSelectedGroupIds}
              placeholder={t("users.pick_group")}
              helperText={t("users.groups_help")}
              noOptionsText={t("users.no_more_groups")}
              disabled={saving}
            />
            <UsageGroupField
              groups={groups}
              value={selectedUsageGroupId}
              onChange={setSelectedUsageGroupId}
              disabled={saving}
            />
          </Section>
          {dialogError && <Alert severity="error">{dialogError}</Alert>}
        </Stack>
      </FormDialog>

      <DeveloperModeDialog
        user={developerModeOf}
        onClose={() => setDeveloperModeOf(null)}
        onSaved={() => {
          setDeveloperModeOf(null);
          void load();
        }}
      />

      {/* ── Create user dialog: account, access, groups ── */}
      <FormDialog
        open={createOpen}
        title={t("users.create_title")}
        loading={creating}
        submitLabel={t("users.create")}
        cancelLabel={t("common.cancel")}
        submitDisabled={!newEmail.trim() || newPassword.length < MIN_PASSWORD_LENGTH}
        onSubmit={handleCreate}
        onClose={() => setCreateOpen(false)}
      >
        <Stack spacing={3} sx={{ mt: 1 }}>
          <Section id="user-new-account" title={t("users.section_account")}>
            <Stack spacing={1.5} data-tour-id="users.new.account">
              <TextField
                label={t("auth.email")}
                type="email"
                value={newEmail}
                onChange={(e) => setNewEmail(e.target.value)}
                fullWidth
                required
                size="small"
                disabled={creating}
              />
              <TextField
                label={t("auth.password")}
                type="password"
                value={newPassword}
                onChange={(e) => setNewPassword(e.target.value)}
                fullWidth
                required
                size="small"
                disabled={creating}
                helperText={t("users.password_help", { min: MIN_PASSWORD_LENGTH })}
                inputProps={{ minLength: MIN_PASSWORD_LENGTH }}
              />
            </Stack>
          </Section>
          <Section id="user-new-access" title={t("users.section_access")}>
            <Stack spacing={1.5} data-tour-id="users.new.roles">
              <FormControlLabel
                control={
                  <Switch
                    checked={newSuperuser}
                    onChange={(e) => setNewSuperuser(e.target.checked)}
                    disabled={creating}
                  />
                }
                label={t("users.superuser")}
              />
              <ChipPicker
                name="new-user-roles"
                label={t("users.roles")}
                options={roleChoices}
                value={newRoleIds}
                onChange={setNewRoleIds}
                placeholder={t("users.pick_role")}
                helperText={roles.length ? t("users.roles_help") : t("users.no_roles_available")}
                noOptionsText={t("users.no_more_roles")}
                disabled={creating}
              />
            </Stack>
            <RolePermissions roles={picked(newRoleIds)} />
          </Section>
          <Section id="user-new-groups" title={t("users.groups")}>
            <ChipPicker
              name="new-user-groups"
              label={t("users.groups")}
              options={newGroupChoices}
              value={newGroupIds}
              onChange={setNewGroupIds}
              placeholder={t("users.pick_group")}
              helperText={t("users.groups_help")}
              noOptionsText={t("users.no_more_groups")}
              disabled={creating}
            />
            <UsageGroupField groups={groups} value={newUsageGroupId} onChange={setNewUsageGroupId} disabled={creating} />
          </Section>
          {dialogError && <Alert severity="error">{dialogError}</Alert>}
        </Stack>
      </FormDialog>

      <UserApiTokensDialog user={tokensOf} onClose={() => setTokensOf(null)} />
      {signInsOf && <UserSignInsDialog key={signInsOf.id} user={signInsOf} onClose={() => setSignInsOf(null)} />}
      <RightsDialog user={rightsOf} users={users} onClose={() => setRightsOf(null)} onChanged={() => void load()} />
      <ResetLinkDialog user={resetLinkOf} onClose={() => setResetLinkOf(null)} />

      {/* ── Suspend user dialog ── */}
      <ConfirmDialog
        open={!!suspendTarget}
        title={t("users.suspend.title")}
        message={t("users.suspend.confirm", { email: suspendTarget?.email ?? "" })}
        confirmLabel={t("users.suspend.action")}
        cancelLabel={t("common.cancel")}
        loading={suspending}
        onConfirm={() => suspendTarget && void setActive(suspendTarget, false)}
        onClose={() => setSuspendTarget(null)}
      />

      {/* ── Delete user dialog ── */}
      <ConfirmDialog
        open={!!deleteTarget}
        title={t("users.delete_title")}
        message={t("users.delete_confirm", { email: deleteTarget?.email ?? "" })}
        confirmLabel={t("common.delete")}
        cancelLabel={t("common.cancel")}
        loading={deleting}
        onConfirm={confirmDelete}
        onClose={() => setDeleteTarget(null)}
      />
    </>
  );
}
