/**
 * Caps per machine are typed in percent and saved as shares, with the rest of
 * the cluster's config; the server's host is one machine or none.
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
  it("shows the stored caps in percent and the server's host", () => {
    render(
      <MachineCapsCard
        cluster={cluster({ machine_caps: { [WORKER.id]: 0.6 }, server_host_machine: HEAD.id })}
        machines={[HEAD, WORKER]}
      />,
    );

    expect(screen.getByRole("checkbox", { name: "spark-a runs the Fadenstack server" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "spark-b runs the Fadenstack server" })).not.toBeChecked();
    expect(screen.getByRole("textbox", { name: "Cap for spark-b in percent" })).toHaveValue("60");
    expect(screen.getByRole("textbox", { name: "Cap for spark-a in percent" })).toHaveAttribute(
      "placeholder",
      "From faden tune",
    );
  });

  it("saves caps as shares and keeps the rest of the config", async () => {
    vi.spyOn(inferenceApi, "getEnvironment").mockResolvedValue(cluster({ ray_tls: true, head_runs_models: false }));
    const saved = vi.spyOn(inferenceApi, "updateEnvironment").mockResolvedValue({} as InferenceEnvironment);
    render(<MachineCapsCard cluster={cluster({ ray_tls: true })} machines={[HEAD, WORKER]} />);

    fireEvent.click(screen.getByRole("checkbox", { name: "spark-a runs the Fadenstack server" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Cap for spark-b in percent" }), { target: { value: "55" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(saved).toHaveBeenCalledWith(ENV, {
        config: {
          ray_tls: true,
          head_runs_models: false,
          machine_caps: { [WORKER.id]: 0.55 },
          server_host_machine: HEAD.id,
        },
      }),
    );
    expect(await screen.findByText("Saved.")).toBeInTheDocument();
  });

  it("refuses a cap that is not a whole number from 1 to 100", () => {
    render(<MachineCapsCard cluster={cluster({})} machines={[HEAD]} />);

    fireEvent.change(screen.getByRole("textbox", { name: "Cap for spark-a in percent" }), { target: { value: "150" } });

    expect(screen.getByText(/whole number from 1 to 100/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("clears the server's host when it is unticked", async () => {
    vi.spyOn(inferenceApi, "getEnvironment").mockResolvedValue(cluster({ server_host_machine: HEAD.id }));
    const saved = vi.spyOn(inferenceApi, "updateEnvironment").mockResolvedValue({} as InferenceEnvironment);
    render(<MachineCapsCard cluster={cluster({ server_host_machine: HEAD.id })} machines={[HEAD]} />);

    fireEvent.click(screen.getByRole("checkbox", { name: "spark-a runs the Fadenstack server" }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(saved).toHaveBeenCalledWith(ENV, { config: { machine_caps: {} } }));
  });
});
