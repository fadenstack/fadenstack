import { describe, expect, it } from "vitest";

import { readUpdateSettings, rebootPolicyLabel, writeUpdateSettings } from "./nodeProfileUpdates";

describe("readUpdateSettings", () => {
  it("reads what a seeded profile stores", () => {
    expect(
      readUpdateSettings({
        source_type: "online",
        reboot_policy: "never",
        package_manager: "auto",
        upgrade_command: "dist-upgrade",
        firmware_enabled: false,
      }),
    ).toEqual({ package_manager: "auto", upgrade_command: "dist-upgrade", reboot_policy: "never", firmware_enabled: false });
  });

  it("gives the agent's own defaults for what is missing or unknown", () => {
    const defaults = { package_manager: "auto", upgrade_command: "upgrade", reboot_policy: "prompt", firmware_enabled: true };
    expect(readUpdateSettings({})).toEqual(defaults);
    expect(readUpdateSettings(null)).toEqual(defaults);
    expect(
      readUpdateSettings({ package_manager: "brew", upgrade_command: "full-upgrade", reboot_policy: 1, firmware_enabled: "yes" }),
    ).toEqual(defaults);
  });
});

describe("writeUpdateSettings", () => {
  it("keeps the keys the form does not show", () => {
    const settings = readUpdateSettings({ reboot_policy: "if_required" });
    expect(writeUpdateSettings({ source_type: "online", reboot_policy: "prompt" }, settings)).toEqual({
      source_type: "online",
      package_manager: "auto",
      upgrade_command: "upgrade",
      reboot_policy: "if_required",
      firmware_enabled: true,
    });
    expect(writeUpdateSettings(undefined, settings)).toEqual(settings);
  });
});

describe("rebootPolicyLabel", () => {
  it("names each policy's text", () => {
    expect(rebootPolicyLabel("if_required")).toBe("node_profiles.reboot_if_required");
  });
});
