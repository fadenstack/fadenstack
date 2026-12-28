/**
 * The head machine's accelerator can be kept out of Ray from two machines on;
 * switching it restarts the cluster, so the card asks first.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { inferenceApi, type InferenceEnvironment } from "~/api/inference";

import HeadModelsCard from "./HeadModelsCard";

const ENV = "3f0c2a52-6a0e-4a8e-9f55-2f6f3c1d9b11";

function cluster(config: Record<string, unknown>, observed: Record<string, unknown> = {}): InferenceEnvironment {
  return {
    id: ENV,
    desired_state: "running",
    config,
    observed_status: { converged_generation: 3, ...observed },
  } as unknown as InferenceEnvironment;
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("HeadModelsCard", () => {
  it("shows nothing on a cluster of one machine that runs models on its head", () => {
    const { container } = render(<HeadModelsCard cluster={cluster({})} machines={1} />);

    expect(container).toBeEmptyDOMElement();
  });

  it("asks before switching it off, then saves it with the rest of the config", async () => {
    vi.spyOn(inferenceApi, "getEnvironment").mockResolvedValue(
      cluster({ serve_http_port: 8010, ray_tls: true }),
    );
    const saved = vi.spyOn(inferenceApi, "updateEnvironment").mockResolvedValue({} as InferenceEnvironment);
    const switched = vi.fn();
    render(<HeadModelsCard cluster={cluster({ serve_http_port: 8010, ray_tls: true })} machines={2} onSwitched={switched} />);

    expect(screen.getByText("Runs models")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("switch", { name: "Run models on the head machine" }));
    expect(saved).not.toHaveBeenCalled();
    expect(screen.getByText(/need room on the other machines/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Restart the cluster" }));
    await waitFor(() =>
      expect(saved).toHaveBeenCalledWith(ENV, {
        config: { serve_http_port: 8010, ray_tls: true, head_runs_models: false },
      }),
    );
    await waitFor(() => expect(switched).toHaveBeenCalled());
  });

  it("leaves the config alone when the operator cancels", () => {
    const saved = vi.spyOn(inferenceApi, "updateEnvironment");
    render(<HeadModelsCard cluster={cluster({})} machines={3} />);

    fireEvent.click(screen.getByRole("switch", { name: "Run models on the head machine" }));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    expect(saved).not.toHaveBeenCalled();
    expect(screen.getByRole("switch", { name: "Run models on the head machine" })).toBeChecked();
  });

  it("says the cluster is restarting until the head runs as set", () => {
    render(<HeadModelsCard cluster={cluster({ head_runs_models: false }, { head_runs_models: true })} machines={2} />);

    expect(screen.getByText("Restarting")).toBeInTheDocument();
  });

  it("stays on a cluster that lost machines while it is off, so it can be switched back on", () => {
    render(<HeadModelsCard cluster={cluster({ head_runs_models: false }, { head_runs_models: false })} machines={1} />);

    expect(screen.getByText("Coordinates only")).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: "Run models on the head machine" })).not.toBeChecked();
  });
});
