/**
 * An administrator confirms before a save approves settings only an administrator may set.
 *
 * Any spec an administrator saves approves those settings (the server's
 * ``engine_guard.approve_spec``), a scale or chat-name change too. So the
 * console asks the server which settings a save would approve
 * (``POST /api/inference/deployments/approval-preview``) and, when there are
 * any, names them before the save goes ahead. The dialog that asks is
 * registered once, for administrators (``DeploymentApprovalConfirm``); with
 * none registered, nothing is asked, as for anyone who is not one, whose
 * save of such settings the server refuses anyway.
 */
import i18n from "i18next";

/** A setting a save would approve; ``value`` is null when it may be a secret (the server hides it). */
export interface ApprovalSetting {
  name: string;
  value: string | null;
}

/** Shows the settings and answers whether the administrator approves them. */
export type ApprovalConfirmer = (settings: ApprovalSetting[]) => Promise<boolean>;

let confirmer: ApprovalConfirmer | null = null;

export function setApprovalConfirmer(next: ApprovalConfirmer | null): void {
  confirmer = next;
}

/** The administrator did not approve: the save did not go ahead. */
export class ApprovalNotConfirmed extends Error {
  readonly code = "approval_not_confirmed";

  constructor() {
    super(i18n.t("deployment_approval.not_confirmed"));
    this.name = "ApprovalNotConfirmed";
  }
}

/** Ask, when a save would approve settings; throws {@link ApprovalNotConfirmed} when the answer is no. */
export async function confirmApproval(preview: () => Promise<ApprovalSetting[]>): Promise<void> {
  const ask = confirmer;
  if (!ask) return;
  const settings = await preview();
  if (settings.length > 0 && !(await ask(settings))) throw new ApprovalNotConfirmed();
}
