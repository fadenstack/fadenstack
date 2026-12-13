/**
 * F3 console conformance guard: cluster controls rendered from a capability document per driver key.
 *
 * ``ray`` and ``vllm-metal`` pass today; ``seam-test`` (a single-machine, single-copy driver)
 * is marked ``it.fails`` until step 8 makes the console read capability documents instead of
 * switching on driver keys.
 */
import { screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { inferenceApi } from "~/api/inference";
import { models as modelsApi } from "~/api/llm";
import { nodesApi } from "~/api/nodes";
import ClusterDetailPage from "~/pages/admin/clusters/ClusterDetailPage";
import {
  ENV_ID,
  MODEL_ID,
  computePools,
  controlPlane,
  deployment,
  endpoints,
  environment,
  environmentMetricsPartial,
  environmentNodes,
  managedNodes,
} from "~/test/inferenceFixtures";
import { renderPage } from "~/test/renderPage";

const MODEL = {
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
};

const CAPABILITIES_BY_KEY: Record<string, Record<string, unknown>> = {
  ray: {
    driver: "ray",
    deployment: { fixed_replicas: true, autoscaling: true },
    topology: { multi_node: true, tensor_parallel: true, pipeline_parallel: true },
    routing: { strategies: ["default", "prefix_affinity"] },
    artifacts: { local_path: true, faden_sync: true },
  },
  "vllm-metal": {
    driver: "vllm-metal",
    deployment: { fixed_replicas: true, autoscaling: false },
    topology: { multi_node: false, tensor_parallel: false, pipeline_parallel: false },
    routing: { strategies: ["default"] },
    artifacts: { local_path: true, faden_sync: true },
  },
  "seam-test": {
    driver: "seam-test",
    deployment: { fixed_replicas: true, autoscaling: false },
    topology: { multi_node: false, tensor_parallel: false, pipeline_parallel: false },
    routing: { strategies: ["default"] },
    artifacts: { local_path: true, faden_sync: true },
  },
};

function mockDetailForDriver(driverKey: string) {
  const env = {
    ...environment,
    capabilities: CAPABILITIES_BY_KEY[driverKey],
  };
  const cp = {
    ...controlPlane,
    driver: driverKey,
  };
  vi.spyOn(inferenceApi, "listEnvironments").mockResolvedValue([env]);
  vi.spyOn(inferenceApi, "getEnvironment").mockResolvedValue(env);
  vi.spyOn(inferenceApi, "listControlPlanes").mockResolvedValue([cp]);
  vi.spyOn(inferenceApi, "getControlPlane").mockResolvedValue(cp);
  vi.spyOn(inferenceApi, "listDrivers").mockResolvedValue(["ray", "vllm-metal", "seam-test"]);
  vi.spyOn(inferenceApi, "listEnvironmentNodes").mockResolvedValue(environmentNodes);
  vi.spyOn(inferenceApi, "listEnvironmentPools").mockResolvedValue(computePools);
  vi.spyOn(inferenceApi, "listDeployments").mockResolvedValue([deployment]);
  vi.spyOn(inferenceApi, "listEndpoints").mockResolvedValue(endpoints);
  vi.spyOn(inferenceApi, "environmentMetrics").mockResolvedValue(environmentMetricsPartial);
  vi.spyOn(inferenceApi, "foundClusters").mockResolvedValue({ clusters: [], unreadable: [] });
  vi.spyOn(nodesApi, "list").mockResolvedValue(managedNodes);
  vi.spyOn(modelsApi, "list").mockResolvedValue([MODEL] as never);
}

async function renderClusterForDriver(driverKey: string) {
  mockDetailForDriver(driverKey);
  renderPage(<ClusterDetailPage />, {
    path: "/admin/clusters/:id",
    initialPath: `/admin/clusters/${ENV_ID}`,
  });
  await screen.findByRole("heading", { name: "dgx-pair" });
  // Wait for the control plane fetch to settle and commit to React state.
  await new Promise((resolve) => setTimeout(resolve, 50));
}

describe("F3 console driver conformance", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("shows multi-node controls for ray from its capability document", async () => {
    await renderClusterForDriver("ray");
    expect(await screen.findByRole("button", { name: "Add machines" })).toBeInTheDocument();
  });

  it("hides multi-node controls for vllm-metal from its capability document", async () => {
    await renderClusterForDriver("vllm-metal");
    expect(screen.queryByRole("button", { name: "Add machines" })).not.toBeInTheDocument();
  });

  it.fails(
    "hides multi-node controls for seam-test from its capability document (step 8: console reads capabilities)",
    async () => {
      await renderClusterForDriver("seam-test");
      expect(screen.queryByRole("button", { name: "Add machines" })).not.toBeInTheDocument();
    },
  );
});
