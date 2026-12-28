/** My tool rules: a person's own rules ask first or switch a tool off; there is no allow. */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { myToolRulesApi, type MyToolRule } from "~/api/myToolRules";
import { renderPage } from "~/test/renderPage";

import MyToolRulesPage from "./MyToolRulesPage";

vi.mock("~/api/myToolRules", () => ({
  myToolRulesApi: { list: vi.fn(), create: vi.fn(), remove: vi.fn() },
}));

const api = vi.mocked(myToolRulesApi);

const MINE: MyToolRule = {
  id: "m-1",
  tool_pattern: "own-planner__*",
  action: "deny",
  agent_id: null,
  created_at: null,
  updated_at: null,
};

beforeEach(() => {
  vi.clearAllMocks();
  api.list.mockResolvedValue([MINE]);
});

describe("MyToolRulesPage", () => {
  it("lists the person's rules and says they only make things stricter", async () => {
    renderPage(<MyToolRulesPage />);
    const row = (await screen.findByText("own-planner__*")).closest("tr")!;
    expect(within(row).getByText("Switch off")).toBeInTheDocument();
    expect(within(row).getByText("All agents")).toBeInTheDocument();
    expect(screen.getByText(/you cannot allow a tool here/)).toBeInTheDocument();
  });

  it("adds a rule that asks first, and offers no allow", async () => {
    api.create.mockResolvedValue({ ...MINE, id: "m-2", tool_pattern: "web_search", action: "approval_required" });
    renderPage(<MyToolRulesPage />);
    await userEvent.click(await screen.findByRole("button", { name: "Add rule" }));
    const dialog = await screen.findByRole("dialog");
    const save = within(dialog).getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();

    await userEvent.click(within(dialog).getByRole("combobox", { name: "Action" }));
    const options = await screen.findAllByRole("option");
    expect(options.map((o) => o.textContent)).toEqual(["Ask first", "Switch off"]);
    await userEvent.click(screen.getByRole("option", { name: "Ask first" }));
    await userEvent.type(within(dialog).getByRole("textbox", { name: "Tool" }), "web_search");
    await userEvent.click(save);

    await waitFor(() =>
      expect(api.create).toHaveBeenCalledWith({ tool_pattern: "web_search", action: "approval_required", agent_id: null }),
    );
    expect(api.list).toHaveBeenCalledTimes(2);
  });

  it("removes a rule after a confirmation", async () => {
    api.remove.mockResolvedValue(undefined);
    renderPage(<MyToolRulesPage />);
    await userEvent.click(await screen.findByRole("button", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(api.remove).toHaveBeenCalledWith("m-1"));
  });
});
