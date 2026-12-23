/** The models in a Mac's store, and deleting one from the console. */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Outlet, Route, Routes } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";

import { nodesApi, type MachineModel, type MachineModels, type NodeCommand } from "~/api/nodes";

import { MacModelsSection } from "./MacModelsSection";

function model(id: string, extra: Partial<MachineModel> = {}): MachineModel {
  return {
    model_id: id,
    name: `org/${id}`,
    hf_repo_id: `org/${id}`,
    status: "ready",
    size_bytes: 512_000_000,
    status_message: null,
    updated_at: "2026-12-22T10:00:00Z",
    in_use: false,
    ...extra,
  };
}

function stub(data: MachineModels) {
  return vi.spyOn(nodesApi, "models").mockResolvedValue(data);
}

function renderSection(permissions?: string[]) {
  const section = <MacModelsSection nodeId="node-mac" />;
  render(
    <MemoryRouter>
      {permissions ? (
        <Routes>
          <Route element={<Outlet context={{ permissions: new Set(permissions) }} />}>
            <Route path="/" element={section} />
          </Route>
        </Routes>
      ) : (
        section
      )}
    </MemoryRouter>,
  );
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("MacModelsSection", () => {
  it("lists each model with its size, and deletes one after a confirmation", async () => {
    stub({ removable: true, models: [model("idle"), model("served", { in_use: true })] });
    const remove = vi.spyOn(nodesApi, "removeModel").mockResolvedValue({ id: "cmd-1" } as NodeCommand);
    renderSection();

    const idle = await screen.findByTestId("mac-model-idle");
    expect(idle).toHaveTextContent("org/idle");
    expect(idle).toHaveTextContent("512 MB");
    // A model a deployment still serves cannot be deleted, and the button says why.
    const served = screen.getByTestId("mac-model-delete-served");
    expect(served).toBeDisabled();
    expect(served).toHaveAccessibleName(/Stop it first/);

    await userEvent.click(screen.getByRole("button", { name: "Delete org/idle from this Mac" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("each shared file that no other model on it uses");
    await userEvent.click(within(dialog).getByRole("button", { name: "Delete" }));

    expect(remove).toHaveBeenCalledWith("node-mac", "idle");
    expect(await within(screen.getByTestId("mac-model-idle")).findByText("Deleting…")).toBeInTheDocument();
    expect(screen.getByTestId("mac-model-delete-idle")).toBeDisabled();
  });

  it("drops the row once the Mac reports the model gone", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const models = stub({ removable: true, models: [model("idle")] });
      vi.spyOn(nodesApi, "removeModel").mockResolvedValue({ id: "cmd-1" } as NodeCommand);
      renderSection();
      await userEvent.click(await screen.findByRole("button", { name: "Delete org/idle from this Mac" }));
      await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Delete" }));
      models.mockResolvedValue({ removable: true, models: [] });
      await vi.advanceTimersByTimeAsync(4_500);
      await waitFor(() => expect(screen.queryByTestId("mac-model-idle")).not.toBeInTheDocument());
      expect(screen.getByText("No model is stored on this Mac.")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows a refusal on the row and offers the button again", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const models = stub({ removable: true, models: [model("idle")] });
      vi.spyOn(nodesApi, "removeModel").mockResolvedValue({ id: "cmd-1" } as NodeCommand);
      renderSection();
      await userEvent.click(await screen.findByRole("button", { name: "Delete org/idle from this Mac" }));
      await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Delete" }));
      models.mockResolvedValue({
        removable: true,
        models: [model("idle", { updated_at: "2026-12-22T10:05:00Z", status_message: "Not deleted: model_in_use" })],
      });
      await vi.advanceTimersByTimeAsync(4_500);
      await waitFor(() => expect(screen.getByTestId("mac-model-idle")).toHaveTextContent("Not deleted: model_in_use"));
      expect(screen.queryByText("Deleting…")).not.toBeInTheDocument();
      expect(screen.getByTestId("mac-model-delete-idle")).toBeEnabled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("says when the Mac's agent cannot delete, and offers no button", async () => {
    stub({ removable: false, models: [model("idle")] });
    renderSection();
    expect(await screen.findByTestId("mac-models-not-removable")).toHaveTextContent("Update the agent");
    expect(screen.queryByTestId("mac-model-delete-idle")).not.toBeInTheDocument();
  });

  it("offers no button without the permission to send machine commands", async () => {
    stub({ removable: true, models: [model("idle")] });
    renderSection(["system.nodes:read"]);
    expect(await screen.findByTestId("mac-model-idle")).toBeInTheDocument();
    expect(screen.queryByTestId("mac-model-delete-idle")).not.toBeInTheDocument();
  });

  it("says so when the list cannot be read", async () => {
    vi.spyOn(nodesApi, "models").mockRejectedValue(new Error("offline"));
    renderSection();
    expect(await screen.findByText("Could not load this Mac's models: offline")).toBeInTheDocument();
  });
});
