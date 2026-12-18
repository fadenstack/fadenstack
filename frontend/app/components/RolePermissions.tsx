/**
 * What roles allow: their permissions by resource. Folded away until asked for, so a picker stays short.
 */
import { useTranslation } from "react-i18next";

import type { RbacPermission, RbacRole } from "~/api/admin";
import { roleLabel } from "~/lib/roleLabels";

import Accordion from "@mui/material/Accordion";
import AccordionDetails from "@mui/material/AccordionDetails";
import AccordionSummary from "@mui/material/AccordionSummary";
import Box from "@mui/material/Box";
import Chip from "@mui/material/Chip";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";

import ExpandMoreIcon from "@mui/icons-material/ExpandMore";

/** Permissions by resource, resources by name: `resource` and its actions as chips. */
export function PermissionList({ permissions }: { permissions: RbacPermission[] }) {
  const { t } = useTranslation();
  if (!permissions.length) {
    return (
      <Typography variant="body2" color="text.secondary">
        {t("roles.no_permissions")}
      </Typography>
    );
  }
  const byResource = new Map<string, string[]>();
  for (const p of permissions) byResource.set(p.resource, [...(byResource.get(p.resource) ?? []), p.action]);
  return (
    <Stack spacing={0.75} data-permission-list>
      {[...byResource.entries()]
        .sort(([a], [b]) => a.localeCompare(b))
        .map(([resource, actions]) => (
          <Stack key={resource} direction="row" gap={1} alignItems="baseline" flexWrap="wrap">
            <Typography variant="body2" sx={{ fontFamily: "monospace", minWidth: 140 }}>
              {resource}
            </Typography>
            <Stack direction="row" gap={0.5} flexWrap="wrap">
              {[...actions].sort().map((action) => (
                <Chip key={action} size="small" variant="outlined" label={action} />
              ))}
            </Stack>
          </Stack>
        ))}
    </Stack>
  );
}

/** An expander under a role picker: each picked role with what it allows. Nothing while no role is picked. */
export function RolePermissions({ roles }: { roles: RbacRole[] }) {
  const { t } = useTranslation();
  if (!roles.length) return null;
  const distinct = new Set(roles.flatMap((r) => r.permissions.map((p) => p.id))).size;
  return (
    <Accordion disableGutters variant="outlined" sx={{ "&:before": { display: "none" } }} data-role-permissions>
      <AccordionSummary expandIcon={<ExpandMoreIcon />}>
        <Typography variant="body2">{t("roles.what_they_allow", { count: distinct })}</Typography>
      </AccordionSummary>
      <AccordionDetails>
        <Stack spacing={2}>
          {roles.map((role) => (
            <Box key={role.id}>
              <Typography variant="subtitle2" sx={{ mb: 0.75 }}>
                {t("users.role_permissions", { name: roleLabel(role.name, t), count: role.permissions.length })}
              </Typography>
              <PermissionList permissions={role.permissions} />
            </Box>
          ))}
        </Stack>
      </AccordionDetails>
    </Accordion>
  );
}
