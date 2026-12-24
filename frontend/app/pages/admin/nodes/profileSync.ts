import type { ManagedNode, NodeProfile } from "~/api/nodes";

export type ProfileSyncState = "applied" | "pending";

/**
 * Whether the machine confirmed holding the version of the profile assigned to it. The server sends
 * the profile on every change and keeps the revision the agent answered with (backend
 * services/nodes/service.py, ``profile_revision`` and ``_record_profile_applied``). Null without a
 * profile, or when the server gives no revision.
 */
export function profileSyncState(
  node: Pick<ManagedNode, "profile_id" | "profile_applied">,
  profile: Pick<NodeProfile, "id" | "sync_revision"> | undefined,
): ProfileSyncState | null {
  if (!node.profile_id || !profile || profile.id !== node.profile_id || !profile.sync_revision) {
    return null;
  }
  return node.profile_applied === profile.sync_revision ? "applied" : "pending";
}
