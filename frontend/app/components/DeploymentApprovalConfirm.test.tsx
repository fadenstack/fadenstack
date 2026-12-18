/**
 * Before an administrator's save approves settings only an administrator may set, the console names them
 * and asks (DeploymentApprovalConfirm.tsx, lib/engine/approval.ts); a no means the save does not go ahead.
 */
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { inferenceApi } from "~/api/inference";
import { ApprovalNotConfirmed, confirmApproval } from "~/lib/engine/approval";

import { DeploymentApprovalConfirm } from "./DeploymentApprovalConfirm";

const fetchMock = vi.fn();
const HELD = [
  { name: "engine.config.allowed_local_media_path", value: "/models/media" },
  { name: "engine.config.hf_token", value: null },
  { name: "engine.config.trust_remote_code", value: "true" },
];
const SPEC = { api_version: "inference.fadenstack.com/v1alpha1", engine: { name: "vllm", config: {} } };

function answer(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("an administrator's save that approves settings", () => {
  it("names the settings with their values, and saves only after the administrator approves", async () => {
    render(<DeploymentApprovalConfirm isSuperuser />);
    fetchMock.mockImplementation(async (url: string) =>
      String(url).endsWith("/deployments/approval-preview") ? answer({ settings: HELD }) : answer({ id: "d1" }),
    );
    let saved = false;
    const save = inferenceApi.updateDeployment("d1", { spec: SPEC }).then(() => { saved = true; });

    const list = await screen.findByTestId("deployment-approval-settings");
    const rows = within(list).getAllByRole("listitem");
    expect(rows).toHaveLength(3);
    expect(rows[0]).toHaveTextContent("engine.config.allowed_local_media_path/models/media");
    // A setting that may be a secret shows no value, and says so.
    expect(rows[1]).toHaveTextContent("engine.config.hf_token (value not shown, as it may be a secret)");
    expect(rows[2]).toHaveTextContent("engine.config.trust_remote_codetrue");
    expect(screen.getByText("Approve settings only an administrator may set?")).toBeInTheDocument();
    const preview = JSON.parse(String(fetchMock.mock.calls[0][1].body));
    expect(preview).toEqual({ spec: SPEC, deployment_id: "d1" });
    expect(fetchMock).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Approve and save" }));
    await save;
    expect(saved).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(String(fetchMock.mock.calls[1][0])).toMatch(/\/deployments\/d1$/);
  });

  it("does not save when the administrator cancels", async () => {
    render(<DeploymentApprovalConfirm isSuperuser />);
    fetchMock.mockResolvedValue(answer({ settings: HELD }));
    const save = inferenceApi.createDeployment({ environment_id: "e", model_id: "m", name: "n", spec: SPEC });
    fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    await expect(save).rejects.toBeInstanceOf(ApprovalNotConfirmed);
    await expect(save).rejects.toThrow("Not saved: the settings were not approved.");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("asks nothing when the save approves nothing", async () => {
    render(<DeploymentApprovalConfirm isSuperuser />);
    fetchMock.mockImplementation(async (url: string) =>
      String(url).endsWith("/approval-preview") ? answer({ settings: [] }) : answer({ id: "d1" }),
    );
    await inferenceApi.updateDeployment("d1", { spec: SPEC });
    expect(screen.queryByTestId("deployment-approval-settings")).not.toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("does not ask for a start or a stop, which sends no spec", async () => {
    render(<DeploymentApprovalConfirm isSuperuser />);
    fetchMock.mockResolvedValue(answer({ id: "d1" }));
    await inferenceApi.updateDeployment("d1", { desired_state: "stopped" });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/deployments\/d1$/);
  });

  it("asks nothing for someone who is not an administrator; the server refuses such a save", async () => {
    const { unmount } = render(<DeploymentApprovalConfirm isSuperuser={false} />);
    const preview = vi.fn(async () => HELD);
    await act(() => confirmApproval(preview));
    expect(preview).not.toHaveBeenCalled();
    unmount();
  });

  it("stops asking once it is gone", async () => {
    const { unmount } = render(<DeploymentApprovalConfirm isSuperuser />);
    unmount();
    const preview = vi.fn(async () => HELD);
    await confirmApproval(preview);
    await waitFor(() => expect(preview).not.toHaveBeenCalled());
  });
});
