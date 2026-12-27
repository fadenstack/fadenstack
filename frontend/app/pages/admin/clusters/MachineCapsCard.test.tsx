/**
 * Only the server's host is chosen here: one machine or none, saved with the
 * rest of the cluster's config. Caps per machine are not offered.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { inferenceApi, type InferenceEnvironment } from "~/api/inference";

import MachineCapsCard from "./MachineCapsCard";

const ENV = "6c1f6b9e-5c43-4a8b-9a77-0d3f1e2b4c55";
const HEAD = { id: "11111111-1111-4111-8111-111111111111", name: "spark-a" };
const WORKER = { id: "22222222-2222-4222-8222-222222222222", name: "spark-b" };

function cluster(config: Record<string, unknown>): InferenceEnvironment {
  return { id: ENV, config } as unknown as InferenceEnvironment;
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("MachineCapsCard", () => {
  it("shows the server's host and no cap fields", () => {
    render(<MachineCapsCard cluster={cluster({ server_host_machine: HEAD.id })} machines={[HEAD, WORKER]} />);

    expect(screen.getByRole("checkbox", { name: "spark-a runs the Fadenstack server" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "spark-b runs the Fadenstack server" })).not.toBeChecked();
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
  });

  it("saves the server's host, keeps the rest of the config and drops a cap per machine", async () => {
    vi.spyOn(inferenceApi, "getEnvironment").mockResolvedValue(
      cluster({ ray_tls: true, head_runs_models: false, machine_caps: { [WORKER.id]: 0.6 } }),
    );
    const saved = vi.spyOn(inferenceApi, "updateEnvironment").mockResolvedValue({} as InferenceEnvironment);
    render(<MachineCapsCard cluster={cluster({ ray_tls: true })} machines={[HEAD, WORKER]} />);

    fireEvent.click(screen.getByRole("checkbox", { name: "spark-a runs the Fadenstack server" }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(saved).toHaveBeenCalledWith(ENV, {
        config: { ray_tls: true, head_runs_models: false, server_host_machine: HEAD.id },
      }),
    );
    expect(await screen.findByText("Saved.")).toBeInTheDocument();
  });

  it("moves the mark when another machine is ticked", () => {
    render(<MachineCapsCard cluster={cluster({ server_host_machine: HEAD.id })} machines={[HEAD, WORKER]} />);

    fireEvent.click(screen.getByRole("checkbox", { name: "spark-b runs the Fadenstack server" }));

    expect(screen.getByRole("checkbox", { name: "spark-a runs the Fadenstack server" })).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: "spark-b runs the Fadenstack server" })).toBeChecked();
  });

  it("clears the server's host when it is unticked", async () => {
    vi.spyOn(inferenceApi, "getEnvironment").mockResolvedValue(cluster({ server_host_machine: HEAD.id }));
    const saved = vi.spyOn(inferenceApi, "updateEnvironment").mockResolvedValue({} as InferenceEnvironment);
    render(<MachineCapsCard cluster={cluster({ server_host_machine: HEAD.id })} machines={[HEAD]} />);

    fireEvent.click(screen.getByRole("checkbox", { name: "spark-a runs the Fadenstack server" }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(saved).toHaveBeenCalledWith(ENV, { config: {} }));
  });
});
