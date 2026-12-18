/**
 * The question before an administrator's save approves settings only an administrator may set.
 *
 * Mounted once in the admin layout. For an administrator it registers the
 * confirmer that ``confirmApproval`` (lib/engine/approval.ts) calls before
 * every deployment save, and shows the settings the save would approve.
 */
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";

import { ConfirmDialog } from "~/components/ConfirmDialog";
import { setApprovalConfirmer } from "~/lib/engine/approval";

interface Asked {
  settings: string[];
  answer: (approved: boolean) => void;
}

export function DeploymentApprovalConfirm({ isSuperuser }: { isSuperuser: boolean }) {
  const { t } = useTranslation();
  const [asked, setAsked] = useState<Asked | null>(null);

  useEffect(() => {
    if (!isSuperuser) return undefined;
    setApprovalConfirmer(
      (settings) => new Promise<boolean>((resolve) => setAsked({ settings, answer: resolve })),
    );
    return () => setApprovalConfirmer(null);
  }, [isSuperuser]);

  function answer(approved: boolean) {
    asked?.answer(approved);
    setAsked(null);
  }

  return (
    <ConfirmDialog
      open={asked !== null}
      title={t("deployment_approval.title")}
      message={
        <>
          <Typography variant="body2">{t("deployment_approval.message")}</Typography>
          <Box component="ul" data-testid="deployment-approval-settings" sx={{ mt: 1, mb: 0, pl: 3 }}>
            {asked?.settings.map((name) => (
              <li key={name}>
                <Typography variant="body2" component="code" sx={{ fontFamily: "monospace" }}>
                  {name}
                </Typography>
              </li>
            ))}
          </Box>
        </>
      }
      confirmLabel={t("deployment_approval.confirm")}
      confirmColor="warning"
      cancelLabel={t("common.cancel")}
      maxWidth="sm"
      onConfirm={() => answer(true)}
      onClose={() => answer(false)}
    />
  );
}
