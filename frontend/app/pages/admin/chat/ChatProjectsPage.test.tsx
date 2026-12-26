
/** The admin project list picks up new projects without a reload. */
import { act, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { chatAdmin, type ChatProject } from "~/api/chat";
import { renderPage } from "~/test/renderPage";

import ChatProjectsPage from "./ChatProjectsPage";

const PROJECT = {
  id: "5b1d2c3e-7b44-4d0a-9e51-0c6d2b8f1a01",
  tenant_id: "t",
  user_id: "user-1",
  model_alias: null,
  created_at: "2026-12-26T08:00:00Z",
  updated_at: "2026-12-26T08:05:00Z",
} as unknown as ChatProject;

/** Let the timers run on, and the requests they start settle. */
async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

describe("ChatProjectsPage, refreshing on its own", () => {
  beforeEach(() => vi.useFakeTimers({ shouldAdvanceTime: true }));
  afterEach(() => vi.useRealTimers());

  it("lists the projects again every thirty seconds", async () => {
    const list = vi.spyOn(chatAdmin, "listProjects").mockResolvedValue([PROJECT]);
    renderPage(<ChatProjectsPage />);
    await screen.findByText("user-1");
    const first = list.mock.calls.length;

    list.mockResolvedValue([PROJECT, { ...PROJECT, id: "6c2e3d4f-0000-4000-8000-000000000002", user_id: "user-late" }]);
    await advance(30_100);
    expect(list.mock.calls.length).toBeGreaterThan(first);
    expect(await screen.findByText("user-late")).toBeInTheDocument();
  });
});
