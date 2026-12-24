/**
 * What the console offers for an environment depends on its driver: a Ray
 * cluster has a network plan, drains, several machines and scaling; a
 * standalone environment is one Mac running one model at a time, with none of those.
 */
export const RAY_DRIVER = "ray";
export const STANDALONE_DRIVER = "vllm-metal";

export interface DriverUi {
  /** Network plan and Ray fabric. */
  network: boolean;
  /** Draining a machine out of a cluster. */
  drain: boolean;
  /** More than one machine. */
  multiNode: boolean;
  /** Changing the number of copies. */
  scaling: boolean;
}

/** An unknown driver (none loaded yet) is treated as Ray, as before this existed. */
export function driverUi(driver: string | null | undefined): DriverUi {
  if (driver === STANDALONE_DRIVER) return { network: false, drain: false, multiNode: false, scaling: false };
  return { network: true, drain: true, multiNode: true, scaling: true };
}

/** A node whose agent can serve models natively (a Mac). */
export function isNativeNode(capabilities: Record<string, unknown> | undefined | null): boolean {
  return Number(capabilities?.native_runtime ?? 0) > 0;
}

/** A Mac: the agent says so by its native runtime, or by reporting darwin as its OS. */
export function isMacNode(capabilities: Record<string, unknown> | undefined | null): boolean {
  const os = String(capabilities?.os ?? "").toLowerCase();
  return isNativeNode(capabilities) || os.startsWith("darwin") || os.startsWith("macos");
}

/**
 * Whether the console offers System Updates: the agent manages them on Linux only and refuses
 * them on macOS and Windows (agent system_updater.py). A machine whose OS is not reported yet
 * keeps the button, as before.
 */
export function hasSystemUpdates(capabilities: Record<string, unknown> | undefined | null): boolean {
  const os = String(capabilities?.os ?? "").toLowerCase();
  return !isMacNode(capabilities) && !os.startsWith("windows");
}
