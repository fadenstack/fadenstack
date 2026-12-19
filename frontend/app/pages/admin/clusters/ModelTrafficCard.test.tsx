/**
 * Where a cluster's Serve cannot go behind the model-TLS proxy, the card says
 * why, and only a superuser turns on an open listener -- after a warning.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { auth } from "~/api/auth";
import { inferenceApi, type InferenceEnvironment, type ModelTlsStatus } from "~/api/inference";

import ModelTrafficCard from "./ModelTrafficCard";

const ENV = "89ed5f75-078c-4d9a-8ac7-09255fe29db6";

function status(overrides: Partial<ModelTlsStatus> = {}): ModelTlsStatus {
  return {
    enabled: true,
    head_supported: false,
    head_agent_version: "0.1.17",
    protected: [],
    plain: [],
    can_move: false,
    open_listener_allowed: false,
    off_reason: "agent",
    ...overrides,
  };
}

function asUser(superuser: boolean) {
  vi.spyOn(auth, "me").mockResolvedValue({ is_superuser: superuser } as Awaited<ReturnType<typeof auth.me>>);
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("ModelTrafficCard", () => {
  it("says why the proxy cannot be used and that new models wait", async () => {
    asUser(false);
    vi.spyOn(inferenceApi, "modelTls").mockResolvedValue(status());
    render(<ModelTrafficCard environmentId={ENV} />);

    expect(await screen.findByText(/cannot run the model-TLS proxy yet/)).toBeInTheDocument();
    expect(screen.getByText(/are not applied until this is fixed/)).toBeInTheDocument();
    expect(screen.getByText("Only a superuser can allow an open listener.")).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: "Allow an open listener" })).toBeDisabled();
  });

  it("lets a superuser allow an open listener after a warning, keeping the rest of the config", async () => {
    asUser(true);
    vi.spyOn(inferenceApi, "modelTls").mockResolvedValue(status({ off_reason: "switched_off", enabled: false }));
    vi.spyOn(inferenceApi, "getEnvironment").mockResolvedValue({
      id: ENV,
      config: { serve_http_port: 8010, node_env_vars: { NCCL_DEBUG: "WARN" } },
    } as unknown as InferenceEnvironment);
    const saved = vi.spyOn(inferenceApi, "updateEnvironment").mockResolvedValue({} as InferenceEnvironment);
    render(<ModelTrafficCard environmentId={ENV} />);

    const toggle = await screen.findByRole("switch", { name: "Allow an open listener" });
    await waitFor(() => expect(toggle).toBeEnabled());
    fireEvent.click(toggle);
    expect(saved).not.toHaveBeenCalled();
    expect(screen.getByText(/without signing in/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Allow" }));
    await waitFor(() =>
      expect(saved).toHaveBeenCalledWith(ENV, {
        config: { serve_http_port: 8010, node_env_vars: { NCCL_DEBUG: "WARN" }, serve_open_listener: true },
      }),
    );
  });

  it("shows nothing for a cluster behind the proxy with no models yet", async () => {
    asUser(true);
    const asked = vi.spyOn(inferenceApi, "modelTls").mockResolvedValue(status({ off_reason: null, head_supported: true }));
    const { container } = render(<ModelTrafficCard environmentId={ENV} />);

    await waitFor(() => expect(asked).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
  });
});
