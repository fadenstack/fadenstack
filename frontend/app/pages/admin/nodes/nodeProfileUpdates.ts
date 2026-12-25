/**
 * The update settings of a machine profile: the only section the machine agent reads
 * (agent faden_agent/system_updater.py, through the dispatcher's system update commands).
 * The profile's six other sections have no reader, so the form leaves them as they are stored;
 * any other key of the update section is kept too.
 */

export const PACKAGE_MANAGERS = ["auto", "apt", "dnf", "yum"] as const;
export const UPGRADE_COMMANDS = ["upgrade", "dist-upgrade"] as const;
export const REBOOT_POLICIES = ["prompt", "if_required", "never"] as const;

export type PackageManager = (typeof PACKAGE_MANAGERS)[number];
export type UpgradeCommand = (typeof UPGRADE_COMMANDS)[number];
export type RebootPolicy = (typeof REBOOT_POLICIES)[number];

export interface UpdateSettings {
  package_manager: PackageManager;
  upgrade_command: UpgradeCommand;
  reboot_policy: RebootPolicy;
  firmware_enabled: boolean;
}

function pick<T extends string>(allowed: readonly T[], value: unknown, fallback: T): T {
  return (allowed as readonly unknown[]).includes(value) ? (value as T) : fallback;
}

/**
 * The settings as the agent reads them: a missing or unknown value is the agent's own default
 * (``auto``, ``upgrade``, ``prompt``; firmware on, which the agent runs only where fwupdmgr is).
 */
export function readUpdateSettings(config: Record<string, unknown> | null | undefined): UpdateSettings {
  const stored = config ?? {};
  return {
    package_manager: pick(PACKAGE_MANAGERS, stored.package_manager, "auto"),
    upgrade_command: pick(UPGRADE_COMMANDS, stored.upgrade_command, "upgrade"),
    reboot_policy: pick(REBOOT_POLICIES, stored.reboot_policy, "prompt"),
    firmware_enabled: typeof stored.firmware_enabled === "boolean" ? stored.firmware_enabled : true,
  };
}

/** The update section to save: *settings* over what is stored, so keys the form does not show stay. */
export function writeUpdateSettings(
  stored: Record<string, unknown> | null | undefined,
  settings: UpdateSettings,
): Record<string, unknown> {
  return { ...(stored ?? {}), ...settings };
}

/** The i18n key of a reboot policy's label. */
export function rebootPolicyLabel(policy: RebootPolicy): string {
  return `node_profiles.reboot_${policy}`;
}
