import { describe, expect, it } from "vitest";

import { driverUi, hasSystemUpdates, isMacNode, isNativeNode } from "./driverCaps";

describe("driverUi", () => {
  it("hides Ray-only controls for a standalone environment", () => {
    expect(driverUi("vllm-metal")).toEqual({ network: false, drain: false, multiNode: false, scaling: false });
  });
  it("keeps everything for ray and for a driver not yet known", () => {
    expect(driverUi("ray").network).toBe(true);
    expect(driverUi(null).drain).toBe(true);
  });
  it("reads a native node from its capability", () => {
    expect(isNativeNode({ native_runtime: 1 })).toBe(true);
    expect(isNativeNode({})).toBe(false);
    expect(isNativeNode(undefined)).toBe(false);
  });
});

describe("isMacNode", () => {
  it("is a Mac by its native runtime or its OS, and Linux is not", () => {
    expect(isMacNode({ native_runtime: 1 })).toBe(true);
    expect(isMacNode({ os: "macOS-26.1-arm64-arm-64bit" })).toBe(true);
    expect(isMacNode({ os: "Darwin" })).toBe(true);
    expect(isMacNode({ os: "Linux-6.8.0-generic-x86_64-with-glibc2.39" })).toBe(false);
    expect(isMacNode({})).toBe(false);
    expect(isMacNode(null)).toBe(false);
  });
});

describe("hasSystemUpdates", () => {
  it("is offered on Linux, and on a machine whose OS is not known yet", () => {
    expect(hasSystemUpdates({ os: "Linux-6.8.0-generic-x86_64-with-glibc2.39" })).toBe(true);
    expect(hasSystemUpdates({})).toBe(true);
    expect(hasSystemUpdates(null)).toBe(true);
  });
  it("is not offered on macOS or Windows, whose updates the agent refuses", () => {
    expect(hasSystemUpdates({ os: "macOS-26.1-arm64-arm-64bit" })).toBe(false);
    expect(hasSystemUpdates({ native_runtime: 1 })).toBe(false);
    expect(hasSystemUpdates({ os: "Windows-11-10.0.26100-SP0" })).toBe(false);
  });
});
