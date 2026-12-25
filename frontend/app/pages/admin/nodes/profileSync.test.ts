import { describe, expect, it } from "vitest";

import { profileSyncState } from "./profileSync";

const profile = { id: "p-1", sync_revision: "p-1:3" };

describe("profileSyncState", () => {
  it("reads applied once the machine confirmed this revision", () => {
    expect(profileSyncState({ profile_id: "p-1", profile_applied: "p-1:3" }, profile)).toBe("applied");
  });

  it("reads pending for an older revision, another profile's, or none confirmed", () => {
    expect(profileSyncState({ profile_id: "p-1", profile_applied: "p-1:2" }, profile)).toBe("pending");
    expect(profileSyncState({ profile_id: "p-1", profile_applied: "p-2:3" }, profile)).toBe("pending");
    expect(profileSyncState({ profile_id: "p-1", profile_applied: null }, profile)).toBe("pending");
  });

  it("says nothing without a profile or a revision", () => {
    expect(profileSyncState({ profile_id: null, profile_applied: "none" }, undefined)).toBeNull();
    expect(profileSyncState({ profile_id: "p-1", profile_applied: "p-1:3" }, undefined)).toBeNull();
    expect(profileSyncState({ profile_id: "p-1", profile_applied: "p-1:3" }, { id: "p-1" })).toBeNull();
    expect(profileSyncState({ profile_id: "p-2", profile_applied: "p-1:3" }, profile)).toBeNull();
  });
});
