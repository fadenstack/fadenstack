
/** The admin attachment list and its summary cards pick up changes without a reload. */
import { act, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { chatAdmin, type ChatAttachment, type ChatStats } from "~/api/chat";
import { renderPage } from "~/test/renderPage";

import ChatAttachmentsPage from "./ChatAttachmentsPage";

const FILE = {
  id: "7d3f4e5a-7b44-4d0a-9e51-0c6d2b8f1a03",
  tenant_id: "t",
  user_id: "user-1",
  session_id: null,
  project_id: null,
  filename: "report.pdf",
  content_type: "application/pdf",
  size_bytes: 2048,
  extraction_status: "completed",
  created_at: "2026-12-26T08:00:00Z",
} as unknown as ChatAttachment;

/** Let the timers run on, and the requests they start settle. */
async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

describe("ChatAttachmentsPage, refreshing on its own", () => {
  beforeEach(() => vi.useFakeTimers({ shouldAdvanceTime: true }));
  afterEach(() => vi.useRealTimers());

  it("lists the attachments and reads the totals again every thirty seconds", async () => {
    const list = vi.spyOn(chatAdmin, "listAttachments").mockResolvedValue([FILE]);
    const stats = vi.spyOn(chatAdmin, "stats").mockResolvedValue({} as ChatStats);
    renderPage(<ChatAttachmentsPage />);
    await screen.findByText("user-1");
    const listed = list.mock.calls.length;
    const counted = stats.mock.calls.length;

    list.mockResolvedValue([FILE, { ...FILE, id: "8e4a5f6b-0000-4000-8000-000000000003", user_id: "user-late" }]);
    await advance(30_100);
    expect(list.mock.calls.length).toBeGreaterThan(listed);
    expect(stats.mock.calls.length).toBeGreaterThan(counted);
    expect(await screen.findByText("user-late")).toBeInTheDocument();
  });
});
