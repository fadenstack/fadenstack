/** SDK tool proposals: listed per agent, and an administrator accepts one with a class. */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { governanceApi, type SdkTool } from "~/api/governance";
import { renderPage } from "~/test/renderPage";

import { SdkToolProposals } from "./SdkToolProposals";

vi.mock("~/api/governance", async (importOriginal) => {
  const actual = await importOriginal<typeof import("~/api/governance")>();
  return {
    ...actual,
    governanceApi: { sdkTools: vi.fn(), acceptSdkTool: vi.fn() },
  };
});

const api = vi.mocked(governanceApi, { deep: true });

const PROPOSED: SdkTool = {
  agent_id: "office",
  name: "insert_table",
  status: "proposed",
  declared_class: "write",
  declared_open_world: false,
  variants_disagree: false,
  declared: true,
  acceptable: true,
  declared_by: ["fadenstack-ts/0.3.6"],
  apps: ["office"],
  description: "Inserts a table into the document.",
  first_seen_at: "2026-12-27T10:00:00Z",
  last_seen_at: "2026-12-27T10:00:00Z",
  accepted_id: null,
  accepted_class: null,
  accepted_open_world: null,
};

beforeEach(() => {
  vi.clearAllMocks();
});

describe("SdkToolProposals", () => {
  it("says so when no app proposed a tool", async () => {
    api.sdkTools.mockResolvedValue([]);
    renderPage(<SdkToolProposals />);
    expect(
      await screen.findByText("No app has proposed SDK tools."),
    ).toBeInTheDocument();
  });

  it("accepts a proposed tool for its agent with the proposed class", async () => {
    api.sdkTools.mockResolvedValue([PROPOSED]);
    api.acceptSdkTool.mockResolvedValue({
      id: "row-1",
      tenant_id: "default",
      created_at: null,
      updated_at: null,
      tool_pattern: "insert_table",
      tool_class: "write",
      open_world: false,
      note: null,
      priority: 500,
      origin: "sdk",
      agent_id: "office",
      declared_by: "dotnet 0.3.8",
      created_by: null,
      updated_by: null,
    });
    const onAccepted = vi.fn();
    renderPage(<SdkToolProposals onAccepted={onAccepted} />);

    expect(await screen.findByText("insert_table")).toBeInTheDocument();
    expect(screen.getByText("Proposed")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Accept" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Accept" }),
    );

    await waitFor(() =>
      expect(api.acceptSdkTool).toHaveBeenCalledWith({
        agent_id: "office",
        name: "insert_table",
        tool_class: "write",
        open_world: false,
      }),
    );
    await waitFor(() => expect(onAccepted).toHaveBeenCalled());
    expect(api.sdkTools).toHaveBeenCalledTimes(2);
  });

  it("offers no accept where none is possible, and says why", async () => {
    api.sdkTools.mockResolvedValue([{ ...PROPOSED, name: "delegate", acceptable: false }]);
    renderPage(<SdkToolProposals />);

    const row = (await screen.findByText("delegate")).closest("tr")!;
    expect(within(row).getByText("Stays unclassified")).toBeInTheDocument();
    expect(within(row).queryByRole("button", { name: "Accept" })).not.toBeInTheDocument();
  });

  it("flags a tool whose app version's manifests disagree, showing the stricter class", async () => {
    api.sdkTools.mockResolvedValue([
      PROPOSED,
      { ...PROPOSED, name: "delegate", declared_class: "destructive", variants_disagree: true },
    ]);
    renderPage(<SdkToolProposals />);

    const row = (await screen.findByText("delegate")).closest("tr")!;
    expect(within(row).getByText("Apps disagree")).toBeInTheDocument();
    const other = screen.getByText("insert_table").closest("tr")!;
    expect(within(other).queryByText("Apps disagree")).not.toBeInTheDocument();
  });
});
