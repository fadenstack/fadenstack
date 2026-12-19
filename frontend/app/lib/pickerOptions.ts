/** The choices of the role and group pickers, worded once for every page that offers them. */
import type { Group, RbacRole } from "~/api/admin";
import type { PickerOption } from "~/components/ChipPicker";
import { roleHint, roleLabel } from "~/lib/roleLabels";
import { asTree } from "~/lib/teamTree";

type T = (key: string, options?: Record<string, unknown>) => string;

/** Every role: its name, and below it what it is for (if said) and how many permissions it has. */
export function roleOptions(roles: RbacRole[], t: T): PickerOption[] {
  return roles.map((role) => ({
    id: role.id,
    label: roleLabel(role.name, t),
    hint: [roleHint(role.name, t) ?? role.description, t("roles.permission_count", { count: role.permissions.length })]
      .filter(Boolean)
      .join(" · "),
  }));
}

/** The names of the groups above `id`, top first. */
function pathOf(groups: Map<string, Group>, id: string): string[] {
  const names: string[] = [];
  const seen = new Set<string>([id]);
  let parent = groups.get(id)?.parent_id ?? null;
  while (parent && !seen.has(parent) && groups.has(parent)) {
    seen.add(parent);
    names.unshift(groups.get(parent)!.name);
    parent = groups.get(parent)!.parent_id ?? null;
  }
  return names;
}

/**
 * The groups in tree order, each with the groups above it as its hint. An archived group takes no new
 * members: it is listed (and not pickable) only while it is among `current`, so its chip keeps its name.
 */
export function groupOptions(groups: Group[], current: ReadonlySet<string>, lang: string, t: T): PickerOption[] {
  const byId = new Map(groups.map((g) => [g.id, g]));
  return asTree(groups.filter((g) => !g.archived_at || current.has(g.id)), lang).map(({ team }) => ({
    id: team.id,
    label: team.archived_at ? t("groups.tree.archived_name", { name: team.name }) : team.name,
    hint: pathOf(byId, team.id).join(" › ") || null,
    disabled: Boolean(team.archived_at),
  }));
}
