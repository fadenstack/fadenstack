/**
 * Deployment-detail component tests (Phase 6, WI-5 acceptance).
 *
 * Two things are under test and neither is cosmetic:
 *
 *  1. all ten elements the migration plan requires actually render;
 *  2. the two partial states render as labelled gaps -- not as zeros, not as
 *     errors, not as spinners. That is the difference between an operator
 *     seeing "the worker exports no metrics port" and seeing "0 GPUs".
 */
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { inferenceApi } from "~/api/inference";
import { models as modelsApi } from "~/api/llm";
import { nodesApi } from "~/api/nodes";
import {
  DEPLOYMENT_ID,
  MODEL_ID,
  WORKER_METRICS_REASON,
  artifactsPartial,
  controlPlane,
  deployment,
  deploymentMetricsPartial,
  endpoints,
  environment,
  environmentNodes,
  logPage,
  logPageUnreachable,
  managedNodes,
} from "~/test/inferenceFixtures";
import { renderPage } from "~/test/renderPage";

import InferenceDeploymentDetailPage from "./InferenceDeploymentDetailPage";

const ROUTE = "/admin/inference/deployments/:id";
const URL = `/admin/inference/deployments/${DEPLOYMENT_ID}`;

function mockAll() {
  vi.spyOn(inferenceApi, "getDeployment").mockResolvedValue(deployment);
  vi.spyOn(inferenceApi, "getEnvironment").mockResolvedValue(environment);
  vi.spyOn(inferenceApi, "listEnvironmentNodes").mockResolvedValue(environmentNodes);
  vi.spyOn(inferenceApi, "listEndpoints").mockResolvedValue(endpoints);
  vi.spyOn(inferenceApi, "artifactReadiness").mockResolvedValue(artifactsPartial);
  vi.spyOn(inferenceApi, "deploymentMetrics").mockResolvedValue(
    deploymentMetricsPartial,
  );
  vi.spyOn(inferenceApi, "deploymentLogs").mockResolvedValue(logPage);
  vi.spyOn(nodesApi, "list").mockResolvedValue(managedNodes);
  vi.spyOn(modelsApi, "list").mockResolvedValue([
    {
      id: MODEL_ID,
      display_name: "Qwen3-8B",
      source: "huggingface",
      hf_repo_id: "Qwen/Qwen3-8B",
      hf_revision: "main",
      license_ack_required: false,
      tags: null,
      status: "available",
      instances: [],
      created_at: "2026-09-01T00:00:00Z",
      updated_at: "2026-09-01T00:00:00Z",
    },
  ] as never);
}

async function renderDetail() {
  renderPage(<InferenceDeploymentDetailPage />, {
    path: ROUTE,
    initialPath: URL,
  });
  await screen.findByRole("heading", { name: "qwen-serve" });
}

describe("InferenceDeploymentDetailPage", () => {
  beforeEach(() => {
    mockAll();
  });

  it("marks a Mac (standalone) deployment experimental, and a Ray one not", async () => {
    vi.spyOn(inferenceApi, "getControlPlane").mockResolvedValue({ ...controlPlane, driver: "vllm-metal" });
    const { unmount } = renderPage(<InferenceDeploymentDetailPage />, { path: ROUTE, initialPath: URL });
    await screen.findByRole("heading", { name: "qwen-serve" });
    const chip = await screen.findByTestId("experimental-chip");
    expect(chip).toHaveTextContent("Experimental");
    expect(screen.getByRole("heading", { name: "qwen-serve" }).parentElement).toContainElement(chip);
    unmount();
    vi.spyOn(inferenceApi, "getControlPlane").mockResolvedValue({ ...controlPlane, driver: "ray" });
    await renderDetail();
    await screen.findByText("Health");
    expect(screen.queryByTestId("experimental-chip")).not.toBeInTheDocument();
  });

  it("renders all ten elements the plan requires", async () => {
    await renderDetail();

    // 1. normalized health
    expect(screen.getByText("Health")).toBeInTheDocument();
    expect(screen.getByText("Serving")).toBeInTheDocument();

    // 2. desired / ready replicas
    const replicaLabel = screen.getByText("Copies (ready / wanted)");
    expect(replicaLabel.parentElement).toHaveTextContent("1 / 2");

    // 3. environment
    expect(screen.getByText("Cluster")).toBeInTheDocument();
    // The cluster arrives in a second request, after the deployment names it;
    // the heading only proves the first one landed. Wait for it rather than
    // racing it -- the synchronous lookup passed or failed on scheduling.
    expect(await screen.findByRole("button", { name: "dgx-pair" })).toBeInTheDocument();

    // 4. participating nodes -- scoped, because the hosts also appear in the
    // artifact-readiness table.
    const nodesCard = screen
      .getByText("Machines")
      .closest(".MuiCardContent-root") as HTMLElement;
    expect(within(nodesCard).getByText("gpu-02")).toBeInTheDocument();
    expect(within(nodesCard).getByText("gpu-01")).toBeInTheDocument();
    expect(within(nodesCard).getByText("head")).toBeInTheDocument();
    expect(within(nodesCard).getByText("worker")).toBeInTheDocument();

    // 5. artifact readiness
    expect(screen.getByText("Model files")).toBeInTheDocument();

    // 6. endpoint
    expect(screen.getByText("Endpoints")).toBeInTheDocument();
    expect(screen.getByText("http://10.100.0.1:8000/v1")).toBeInTheDocument();

    // 7. logs
    expect(screen.getByText("Logs")).toBeInTheDocument();
    await screen.findByText(/Started LLMDeployment:qwen/);

    // 8. metrics
    expect(screen.getByText("Metrics")).toBeInTheDocument();
    expect(screen.getByText("faden-qwen-serve")).toBeInTheDocument();
    expect(screen.getByText("RUNNING")).toBeInTheDocument();
    expect(screen.getByText("LLMDeployment:qwen")).toBeInTheDocument();

    // 9. last reconcile / error
    expect(screen.getByText("Last checked")).toBeInTheDocument();
    expect(screen.getByText("Last message")).toBeInTheDocument();
    expect(screen.getByText("application running")).toBeInTheDocument();

    // 10. advanced raw provider status
    expect(
      screen.getByRole("button", { name: "Show raw provider status" }),
    ).toBeInTheDocument();
  });

  it("labels an unreported metrics tier instead of showing a zero", async () => {
    await renderDetail();

    expect(await screen.findByText("Partial metrics")).toBeInTheDocument();
    expect(screen.getByText("node_metrics")).toBeInTheDocument();
    expect(screen.getByText(WORKER_METRICS_REASON)).toBeInTheDocument();

    // The tiers that did report are still shown next to the gap.
    expect(screen.getByText("RUNNING")).toBeInTheDocument();
    expect(
      screen.getByText(/http:\/\/10\.100\.0\.1:38129\/metrics/),
    ).toBeInTheDocument();
  });

  it("shows artifact state per node rather than a spinner", async () => {
    await renderDetail();

    const table = screen
      .getByText("Model files")
      .closest(".MuiCardContent-root") as HTMLElement;

    // Artifact readiness is its own request now, so it lands independently of
    // the deployment itself. Waiting for it is the point of the split: the
    // page frame no longer blocks on the slowest call.
    await waitFor(() =>
      expect(within(table).getByText("ready")).toBeInTheDocument(),
    );

    // A failing node stays visible next to the one that succeeded.
    expect(within(table).getByText("failed")).toBeInTheDocument();
    expect(within(table).getByText("on 1 of 2 machines")).toBeInTheDocument();
    expect(
      within(table).getByText(/snapshot incomplete, retrying/),
    ).toBeInTheDocument();
    expect(within(table).queryByRole("progressbar")).not.toBeInTheDocument();
  });

  it("keeps an unparseable log line instead of dropping it", async () => {
    await renderDetail();

    // A traceback frame has no timestamp and no level; it is the line an
    // operator needs most.
    await screen.findByText(/File "\/opt\/vllm\/engine\.py", line 42/);
  });

  it("explains an empty log page rather than showing nothing", async () => {
    vi.spyOn(inferenceApi, "deploymentLogs").mockResolvedValue(logPageUnreachable);
    await renderDetail();

    await screen.findByText("could not reach the node: timeout");
  });

  it("surfaces a driver that cannot serve logs as a warning, not silence", async () => {
    vi.spyOn(inferenceApi, "deploymentLogs").mockRejectedValue(
      new Error("API 501: driver 'mute' does not support logs"),
    );
    await renderDetail();

    await screen.findByText(/does not support logs/);
  });

  it("scales through a full spec replacement", async () => {
    const update = vi
      .spyOn(inferenceApi, "updateDeployment")
      .mockResolvedValue(deployment);
    await renderDetail();

    await userEvent.click(screen.getByRole("button", { name: /Scale/ }));
    const input = await screen.findByLabelText("Copies");
    fireEvent.change(input, { target: { value: "3" } });
    await userEvent.click(screen.getByRole("button", { name: "Apply" }));

    await waitFor(() => expect(update).toHaveBeenCalled());
    const [, payload] = update.mock.calls[0];
    // v1alpha1 is not partially patchable, and `replicas` / `autoscale` are
    // mutually exclusive, so the scale block must be replaced wholesale.
    expect(payload.spec).toMatchObject({
      api_version: "inference.fadenstack.com/v1alpha1",
      scale: { replicas: 3 },
    });
  });

  it("changes the accelerators per copy with the copies, and says that restarts them", async () => {
    // The 27B on the DGX pair needed one copy per machine (a share over 0.5) and
    // more memory, which the share caps; neither could be set here (2026-10-01).
    const update = vi
      .spyOn(inferenceApi, "updateDeployment")
      .mockResolvedValue(deployment);
    vi.spyOn(inferenceApi, "reconcileDeployment").mockResolvedValue(deployment);
    await renderDetail();

    await userEvent.click(screen.getByRole("button", { name: /Scale/ }));
    const share = await screen.findByLabelText("Accelerators per copy");
    expect(share).toHaveValue(1);
    expect(screen.getByTestId("scale-memory")).toHaveTextContent("80 %");
    expect(screen.queryByTestId("scale-restarts")).not.toBeInTheDocument();

    fireEvent.change(share, { target: { value: "1.5" } });
    expect(screen.getByRole("button", { name: "Apply" })).toBeDisabled();
    fireEvent.change(share, { target: { value: "0.75" } });
    expect(screen.getByTestId("scale-memory")).toHaveTextContent("75 %");
    expect(screen.getByTestId("scale-restarts")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Apply" }));

    await waitFor(() => expect(update).toHaveBeenCalled());
    const [, payload] = update.mock.calls[0];
    expect(payload.spec).toEqual({
      ...deployment.spec,
      scale: { replicas: 2 },
      resources: { replica: { gpus: 0.75 } },
      // The memory comes along in the same save: one restart, not two.
      engine: { name: "vllm", config: { gpu_memory_utilization: 0.75 } },
    });
  });

  it("replaces a memory set for the old share, which would cap the new one", async () => {
    // On .61 the 27B went from 0.35 to 0.7 of an accelerator and kept its
    // gpu_memory_utilization of 0.4: the engine went on taking 40 % (2026-10-01).
    const update = vi
      .spyOn(inferenceApi, "updateDeployment")
      .mockResolvedValue(deployment);
    vi.spyOn(inferenceApi, "reconcileDeployment").mockResolvedValue(deployment);
    vi.spyOn(inferenceApi, "getDeployment").mockResolvedValue({
      ...deployment,
      spec: {
        ...deployment.spec,
        engine: { name: "vllm", config: { gpu_memory_utilization: 0.4, max_num_seqs: 128 } },
        resources: { replica: { gpus: 0.35 } },
      },
    });
    await renderDetail();

    await userEvent.click(screen.getByRole("button", { name: /Scale/ }));
    const share = await screen.findByLabelText("Accelerators per copy");
    expect(screen.getByTestId("scale-memory")).toHaveTextContent("35 %");
    fireEvent.change(share, { target: { value: "1" } });
    expect(screen.getByTestId("scale-memory")).toHaveTextContent("80 %");
    await userEvent.click(screen.getByRole("button", { name: "Apply" }));

    await waitFor(() => expect(update).toHaveBeenCalled());
    const [, payload] = update.mock.calls[0];
    expect(payload.spec?.engine).toEqual({ name: "vllm", config: { gpu_memory_utilization: 0.8, max_num_seqs: 128 } });
    expect(payload.spec?.resources).toEqual({ replica: { gpus: 1 } });
  });

  describe("splitting a copy across accelerators", () => {
    // Flash on the DGX pair, 95 GiB of weights for 121 GiB each, ran out of
    // memory on one accelerator per copy, and the split it needed could only be
    // chosen when the model was deployed (.22, 2026-11-13).
    function twoAccelerators() {
      vi.spyOn(nodesApi, "list").mockResolvedValue(
        managedNodes.map((n) => ({ ...n, capabilities: { gpu_count: 1 } })) as never,
      );
    }

    async function openScale() {
      await renderDetail();
      await userEvent.click(screen.getByRole("button", { name: /Scale/ }));
      return screen.findByLabelText("Accelerators per copy");
    }

    it("splits each copy across 2, keeping the engine's own memory", async () => {
      twoAccelerators();
      const update = vi.spyOn(inferenceApi, "updateDeployment").mockResolvedValue(deployment);
      vi.spyOn(inferenceApi, "reconcileDeployment").mockResolvedValue(deployment);
      vi.spyOn(inferenceApi, "getDeployment").mockResolvedValue({
        ...deployment,
        spec: { ...deployment.spec, engine: { name: "vllm", config: { gpu_memory_utilization: 0.75 } } },
      });
      const field = await openScale();
      // Wait for the machines: the sizes offered follow the cluster's accelerators.
      await screen.findByTestId("scale-capacity");

      fireEvent.change(field, { target: { value: "2" } });
      expect(screen.getByTestId("scale-split")).toHaveTextContent("Each copy is split across 2 accelerators (tensor parallel)");
      expect(screen.getByTestId("scale-memory")).toHaveTextContent("75 %");
      expect(screen.getByTestId("scale-restarts")).toBeInTheDocument();
      expect(screen.getByTestId("scale-capacity")).toHaveTextContent("so up to 1 copy fits");
      fireEvent.change(screen.getByLabelText("Copies"), { target: { value: "1" } });
      await userEvent.click(screen.getByRole("button", { name: "Apply" }));

      await waitFor(() => expect(update).toHaveBeenCalled());
      const [, payload] = update.mock.calls[0];
      expect(payload.spec).toEqual({
        ...deployment.spec,
        // A split copy keeps a vision encoder whole on each accelerator; whether this one sees pictures is not known.
        engine: { name: "vllm", config: { gpu_memory_utilization: 0.75, mm_encoder_tp_mode: "data" } },
        scale: { replicas: 1 },
        resources: { replica: { gpus: 2 } },
        // The compiler wants a copy's accelerators to be its tensor parallel size.
        topology: { tensor_parallel_size: 2 },
      });
    });

    it("leaves the encoder setting out for a model known to see no pictures", async () => {
      twoAccelerators();
      const update = vi.spyOn(inferenceApi, "updateDeployment").mockResolvedValue(deployment);
      vi.spyOn(inferenceApi, "reconcileDeployment").mockResolvedValue(deployment);
      vi.spyOn(inferenceApi, "getDeployment").mockResolvedValue({
        ...deployment,
        spec: { ...deployment.spec, service: { path: "/v1", openai: true, vision: false } },
      });
      const field = await openScale();
      await screen.findByTestId("scale-capacity");

      fireEvent.change(field, { target: { value: "2" } });
      await userEvent.click(screen.getByRole("button", { name: "Apply" }));

      await waitFor(() => expect(update).toHaveBeenCalled());
      const [, payload] = update.mock.calls[0];
      expect((payload.spec?.engine as { config?: unknown } | undefined)?.config).toEqual({});
    });

    it("refuses more than the cluster has, and says what it takes", async () => {
      twoAccelerators();
      const field = await openScale();
      await screen.findByTestId("scale-capacity");

      fireEvent.change(field, { target: { value: "4" } });
      expect(screen.getByRole("button", { name: "Apply" })).toBeDisabled();
      expect(screen.getByText("Enter 0.05 to 1, or 2 to split each copy across that many accelerators.")).toBeInTheDocument();
      fireEvent.change(field, { target: { value: "1.5" } });
      expect(screen.getByRole("button", { name: "Apply" })).toBeDisabled();
    });

    it("puts a split copy back on one accelerator", async () => {
      const update = vi.spyOn(inferenceApi, "updateDeployment").mockResolvedValue(deployment);
      vi.spyOn(inferenceApi, "reconcileDeployment").mockResolvedValue(deployment);
      vi.spyOn(inferenceApi, "getDeployment").mockResolvedValue({
        ...deployment,
        spec: {
          ...deployment.spec,
          topology: { tensor_parallel_size: 2, nodes: 2 },
          resources: { replica: { gpus: 2 } },
        },
      });
      const field = await openScale();
      expect(field).toHaveValue(2);

      fireEvent.change(field, { target: { value: "1" } });
      expect(screen.queryByTestId("scale-split")).toBeNull();
      await userEvent.click(screen.getByRole("button", { name: "Apply" }));

      await waitFor(() => expect(update).toHaveBeenCalled());
      const [, payload] = update.mock.calls[0];
      expect(payload.spec?.resources).toEqual({ replica: { gpus: 1 } });
      // Only the split goes; the rest of the layout stays.
      expect(payload.spec?.topology).toEqual({ nodes: 2 });
      expect(payload.spec?.engine).toEqual(deployment.spec.engine);
    });

    it("lets go of a machine pin when the copy spans machines", async () => {
      twoAccelerators();
      const update = vi.spyOn(inferenceApi, "updateDeployment").mockResolvedValue(deployment);
      vi.spyOn(inferenceApi, "reconcileDeployment").mockResolvedValue(deployment);
      vi.spyOn(inferenceApi, "getDeployment").mockResolvedValue({
        ...deployment,
        spec: { ...deployment.spec, resources: { replica: { gpus: 0.5, machine: "gpu-01" } } },
      });
      const field = await openScale();
      await screen.findByTestId("scale-capacity");

      fireEvent.change(field, { target: { value: "2" } });
      await userEvent.click(screen.getByRole("button", { name: "Apply" }));

      await waitFor(() => expect(update).toHaveBeenCalled());
      const [, payload] = update.mock.calls[0];
      expect(payload.spec?.resources).toEqual({ replica: { gpus: 2 } });
      // Leaving a share: its memory cap goes too.
      expect(payload.spec?.engine).toEqual({
        name: "vllm", config: { gpu_memory_utilization: 0.8, mm_encoder_tp_mode: "data" },
      });
    });

    it("never splits a picture model", async () => {
      twoAccelerators();
      vi.spyOn(inferenceApi, "getDeployment").mockResolvedValue({
        ...deployment,
        spec: { ...deployment.spec, engine: { name: "diffusers", config: {} } },
      });
      const field = await openScale();
      await screen.findByTestId("scale-capacity");

      fireEvent.change(field, { target: { value: "2" } });
      expect(screen.getByRole("button", { name: "Apply" })).toBeDisabled();
      expect(screen.getByText("Enter 0.05 to 1.")).toBeInTheDocument();
    });

    it("leaves a pipeline parallel copy as it is", async () => {
      vi.spyOn(inferenceApi, "getDeployment").mockResolvedValue({
        ...deployment,
        spec: {
          ...deployment.spec,
          topology: { tensor_parallel_size: 2, pipeline_parallel_size: 2 },
          resources: { replica: { gpus: 4 } },
        },
      });
      await renderDetail();

      await userEvent.click(screen.getByRole("button", { name: /Scale/ }));
      await screen.findByLabelText("Copies");
      expect(screen.queryByLabelText("Accelerators per copy")).not.toBeInTheDocument();
    });
  });

  it("offers the deployment in chat by setting the alias, and nothing else", async () => {
    const update = vi
      .spyOn(inferenceApi, "updateDeployment")
      .mockResolvedValue(deployment);
    vi.spyOn(inferenceApi, "reconcileDeployment").mockResolvedValue(deployment);
    await renderDetail();

    expect(screen.getByTestId("chat-alias")).toHaveTextContent("not offered");
    await userEvent.click(screen.getByRole("button", { name: "Offer in chat" }));
    // Proposed from the model, so the operator only has to confirm it.
    const field = await screen.findByLabelText("Offer in chat as");
    expect(field).toHaveValue("qwen3-8b");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(update).toHaveBeenCalled());
    const [, payload] = update.mock.calls[0];
    expect(payload.spec).toEqual({
      ...deployment.spec,
      service: { ...(deployment.spec.service as object), alias: "qwen3-8b" },
    });
  });

  it("sets how long a reply may take to start, in the spec's service and nothing else", async () => {
    // A busy 27B on the DGX pair held requests longer than the gateway's 60 s (2026-10-01).
    const update = vi
      .spyOn(inferenceApi, "updateDeployment")
      .mockResolvedValue(deployment);
    vi.spyOn(inferenceApi, "reconcileDeployment").mockResolvedValue(deployment);
    await renderDetail();

    expect(screen.getByTestId("reply-wait")).toHaveTextContent("the gateway's default (180 s)");
    await userEvent.click(screen.getByTestId("reply-wait-change"));
    const field = await screen.findByLabelText("Seconds");
    await userEvent.type(field, "5");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    await userEvent.clear(field);
    await userEvent.type(field, "300");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(update).toHaveBeenCalled());
    const [, payload] = update.mock.calls[0];
    expect(payload.spec).toEqual({
      ...deployment.spec,
      service: { ...(deployment.spec.service as object), first_token_timeout_sec: 300 },
    });
  });

  it("keeps the cluster and its machines after an action refreshes the page", async () => {
    // The refresh after an action used to re-run the first render's loaders,
    // which had no cluster to ask about, and blanked these cards.
    vi.spyOn(inferenceApi, "updateDeployment").mockResolvedValue(deployment);
    const getEnvironment = vi.mocked(inferenceApi.getEnvironment);
    await renderDetail();
    await screen.findByText("dgx-pair");
    getEnvironment.mockClear();

    await userEvent.click(screen.getByRole("button", { name: "Stop" }));

    await waitFor(() => expect(getEnvironment).toHaveBeenCalledWith(deployment.environment_id));
    expect(screen.getByText("dgx-pair")).toBeInTheDocument();
  });

  it("asks for the change to be acted on at once, not at the next tick", async () => {
    vi.spyOn(inferenceApi, "updateDeployment").mockResolvedValue(deployment);
    const reconcile = vi.spyOn(inferenceApi, "reconcileDeployment").mockResolvedValue(deployment);
    await renderDetail();

    await userEvent.click(screen.getByRole("button", { name: /Scale/ }));
    fireEvent.change(await screen.findByLabelText("Copies"), { target: { value: "2" } });
    await userEvent.click(screen.getByRole("button", { name: "Apply" }));

    await waitFor(() => expect(reconcile).toHaveBeenCalledWith(DEPLOYMENT_ID));
  });

  it("keeps the number being typed when the page refreshes", async () => {
    // The field was reset from every 10 s poll of the deployment, wiping
    // what the operator had typed.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const getDeployment = vi.mocked(inferenceApi.getDeployment);
      await renderDetail();
      await userEvent.click(screen.getByRole("button", { name: /Scale/ }));
      // A number no stored count could reset it to.
      fireEvent.change(await screen.findByLabelText("Copies"), { target: { value: "7" } });

      const polls = getDeployment.mock.calls.length;
      getDeployment.mockResolvedValue({ ...deployment }); // a new object, as a poll brings
      await act(async () => {
        vi.advanceTimersByTime(11_000);
      });
      await waitFor(() => expect(getDeployment.mock.calls.length).toBeGreaterThan(polls));

      expect(screen.getByLabelText("Copies")).toHaveValue(7);
    } finally {
      vi.useRealTimers();
    }
  });

  it("says how many copies fit, and warns past that", async () => {
    vi.spyOn(nodesApi, "list").mockResolvedValue(
      managedNodes.map((n) => ({ ...n, capabilities: { gpu_count: 1 } })) as never,
    );
    await renderDetail();
    await userEvent.click(screen.getByRole("button", { name: /Scale/ }));

    const capacity = await screen.findByTestId("scale-capacity");
    expect(capacity).toHaveTextContent("This cluster has 2, so up to 2 copies fit");
    expect(screen.queryByTestId("scale-over-capacity")).toBeNull();

    fireEvent.change(screen.getByLabelText("Copies"), { target: { value: "3" } });
    expect(await screen.findByTestId("scale-over-capacity")).toHaveTextContent("Only 2 fit");
  });

  it("stops a running deployment through desired state", async () => {
    const update = vi
      .spyOn(inferenceApi, "updateDeployment")
      .mockResolvedValue(deployment);
    await renderDetail();

    await userEvent.click(screen.getByRole("button", { name: "Stop" }));
    await waitFor(() =>
      expect(update).toHaveBeenCalledWith(DEPLOYMENT_ID, {
        desired_state: "stopped",
      }),
    );
  });

  it("reads the whole deployment -- Serve and the engine -- as one log", async () => {
    await renderDetail();
    await waitFor(() =>
      expect(inferenceApi.deploymentLogs).toHaveBeenCalledWith(DEPLOYMENT_ID, { source: "all", tail: 500 }),
    );
  });

  it("says why a start failed at the top, and takes the reader to the errors", async () => {
    const cause = "ValueError: There is no module or parameter named 'ngram_embedding.weight_scale' (on 192.0.2.49)";
    vi.spyOn(inferenceApi, "getDeployment").mockResolvedValue({
      ...deployment,
      phase: "failed",
      phase_message: `Start failed: ${cause}. Not tried again: this error comes back on every attempt.`,
    });
    vi.spyOn(inferenceApi, "deploymentLogs").mockResolvedValue({
      ...logPage,
      source: "all",
      lines: [
        { ts: "2026-09-30T06:44:00Z", level: "INFO", message: "Started LLMDeployment:qwen", source: "replica" },
        { ts: "2026-09-30T06:44:12Z", level: null, message: `(EngineCore pid=1) ${cause}`, source: "engine" },
      ],
    });
    // jsdom has no layout, so no scrollIntoView.
    Element.prototype.scrollIntoView = vi.fn();
    await renderDetail();

    const banner = await screen.findByTestId("start-failure");
    expect(banner).toHaveTextContent("Not tried again");
    await screen.findByText("Started LLMDeployment:qwen");

    await userEvent.click(within(banner).getByRole("button", { name: "Show the errors" }));
    expect(screen.queryByText("Started LLMDeployment:qwen")).not.toBeInTheDocument();
    expect(screen.getByText(/\(EngineCore pid=1\) ValueError/)).toBeInTheDocument();
  });

  it("shows the engine cards and the dashboard link for a Mac (standalone) deployment", async () => {
    // What the standalone driver returns now: the one machine's scrape target,
    // no Ray application or replica table, and the metrics route answers 200
    // (it was 501, which showed "metrics unavailable").
    vi.spyOn(inferenceApi, "deploymentMetrics").mockResolvedValue({
      deployment_id: DEPLOYMENT_ID,
      app_name: "qwen-serve",
      app_status: "running",
      replicas_ready: 1,
      replicas_total: 1,
      deployments: [],
      scrape_targets: [
        { node_id: null, address: "10.0.0.9", port: 9468, url: "http://10.0.0.9:9468/metrics" },
      ],
      traffic: null,
      partials: [],
      observed_at: "2026-11-28T12:00:00Z",
    } as never);
    vi.spyOn(inferenceApi, "deploymentMonitoringStats").mockResolvedValue({
      enabled: true,
      stale: false,
      dashboard_url: "http://grafana.example/d/abc",
      stats: {
        running_requests: 2,
        waiting_requests: 0,
        kv_cache_usage: 12.5,
        prefix_cache_hit_rate: null,
        mtp_acceptance: null,
        generation_tokens_per_sec: 41.2,
        preemption_rate: 0,
      },
    } as never);
    await renderDetail();

    expect(await screen.findByText("41.2")).toBeInTheDocument();
    expect(screen.getByText("12.5%")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Open Grafana dashboard" })).toBeInTheDocument();
    expect(screen.queryByText(/metrics unavailable/i)).not.toBeInTheDocument();
    expect(screen.getByText(/http:\/\/10\.0\.0\.9:9468\/metrics/)).toBeInTheDocument();
  });
});

/** Let the timers run on, and the requests they start settle. */
async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

describe("InferenceDeploymentDetailPage, refreshing on its own", () => {
  beforeEach(() => {
    mockAll();
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  afterEach(() => vi.useRealTimers());

  it("follows the cluster and the machines every ten seconds while the deployment is settling", async () => {
    vi.spyOn(inferenceApi, "getDeployment").mockResolvedValue({ ...deployment, phase: "applying" });
    await renderDetail();
    await screen.findByText("dgx-pair");
    const cluster = vi.mocked(inferenceApi.getEnvironment).mock.calls.length;
    const machines = vi.mocked(nodesApi.list).mock.calls.length;

    vi.mocked(inferenceApi.getEnvironment).mockResolvedValue({ ...environment, name: "dgx-renamed" });
    await advance(10_100);
    expect(vi.mocked(inferenceApi.getEnvironment).mock.calls.length).toBeGreaterThan(cluster);
    expect(vi.mocked(nodesApi.list).mock.calls.length).toBeGreaterThan(machines);
    expect(await screen.findByText("dgx-renamed")).toBeInTheDocument();
  });

  it("leaves the cluster and the machines alone while the deployment is running", async () => {
    await renderDetail();
    await screen.findByText("dgx-pair");
    const cluster = vi.mocked(inferenceApi.getEnvironment).mock.calls.length;
    const machines = vi.mocked(nodesApi.list).mock.calls.length;

    await advance(10_100);
    await advance(10_100);
    expect(vi.mocked(inferenceApi.getEnvironment).mock.calls.length).toBe(cluster);
    expect(vi.mocked(nodesApi.list).mock.calls.length).toBe(machines);
  });
});
