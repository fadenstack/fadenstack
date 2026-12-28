/**
 * Hosting a model: the fit sizes the copy, the suggested settings fill the
 * engine form, and what is sent is what the operator saw.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";

import { inferenceApi, type InferenceDeployment } from "~/api/inference";
import type { Model } from "~/api/llm";
import { marketplaceApi, type Fit, type MarketCluster, type MarketDetail } from "~/api/marketplace";

import { HostModelDialog } from "./HostModelDialog";

const PAIR: MarketCluster = {
  environment_id: "11111111-1111-1111-1111-111111111111",
  name: "dgx-pair",
  status: "ready",
  machines: [],
  vllm_version: "0.27.1",
  gpu_count: 2,
  gpu_bytes: 128e9,
  accelerator: "NVIDIA GB10",
};

const SMALL: MarketCluster = {
  ...PAIR,
  environment_id: "22222222-2222-2222-2222-222222222222",
  name: "workstation",
  gpu_count: 1,
  gpu_bytes: 24e9,
  accelerator: "TITAN RTX",
};

function fit(overrides: Partial<Fit> = {}): Fit {
  return {
    status: "fits",
    gpus_per_copy: 0.25,
    tensor_parallel: 1,
    copies: 8,
    copies_now: 6,
    context: 32768,
    max_context: 40960,
    needed_bytes_per_gpu: 22e9,
    gpu_bytes: 128e9,
    weights_bytes: 16.4e9,
    kv_bytes_per_token: 147456,
    suggested_gpu_memory_utilization: 0.25,
    shareable: true,
    notes: [],
    ...overrides,
  };
}

const DETAIL: MarketDetail = {
  hub: "online",
  model: {
    repo_id: "Qwen/Qwen3-8B",
    name: "Qwen3-8B",
    author: "Qwen",
    params_b: 8.2,
    weights_bytes: 16.4e9,
    format: "safetensors",
    capabilities: ["tools", "reasoning"],
    task: "chat",
    runnable: true,
    max_context: 40960,
    kv_bytes_per_token: 147456,
  },
  clusters: [PAIR, SMALL],
  cluster_id: PAIR.environment_id,
  fits: {
    [PAIR.environment_id]: fit(),
    [SMALL.environment_id]: fit({ status: "too_large", gpus_per_copy: null, copies: 0, copies_now: 0 }),
  },
  suggested: {
    config: {
      enable_auto_tool_choice: true,
      tool_call_parser: "hermes",
      reasoning_parser: "qwen3",
      max_model_len: 32768,
      gpu_memory_utilization: 0.25,
    },
    reasons: { tool_call_parser: "model_family" },
  },
  local: null,
};

const LOCAL: Model = {
  id: "local-1",
  display_name: "my-finetune",
  source: "local_path",
  hf_repo_id: null,
  hf_revision: null,
  license_ack_required: false,
  tags: null,
  status: "available",
  instances: [],
  created_at: "2026-09-21T10:24:55Z",
  updated_at: "2026-09-21T10:24:55Z",
};

function renderDialog(props: Partial<React.ComponentProps<typeof HostModelDialog>> = {}) {
  const onHosted = vi.fn();
  render(
    <MemoryRouter>
      <HostModelDialog open onClose={() => {}} onHosted={onHosted} {...props} />
    </MemoryRouter>,
  );
  return { onHosted };
}

afterEach(() => vi.restoreAllMocks());

const PICTURE_DETAIL: MarketDetail = {
  ...DETAIL,
  model: { ...DETAIL.model, repo_id: "Tongyi-MAI/Z-Image-Turbo", name: "Z-Image-Turbo", task: "images", capabilities: ["images"] },
};

describe("HostModelDialog image generation", () => {
  it("while off, shows the note for a picture model and cannot go on to host it", async () => {
    vi.spyOn(marketplaceApi, "imageGeneration").mockResolvedValue({ enabled: false, code: "images_disabled" });
    vi.spyOn(marketplaceApi, "clusters").mockResolvedValue([PAIR]);
    vi.spyOn(marketplaceApi, "detail").mockResolvedValue({ ...PICTURE_DETAIL, clusters: [PAIR] });
    const host = vi.spyOn(marketplaceApi, "host");
    renderDialog({ repoId: "Tongyi-MAI/Z-Image-Turbo" });

    expect(await screen.findByTestId("images-off-note")).toHaveTextContent("Image generation is off");
    await waitFor(() => expect(screen.getByTestId("host-next")).toBeDisabled());
    expect(screen.queryByTestId("host-picture-steps")).not.toBeInTheDocument();
    expect(host).not.toHaveBeenCalled();
  });

  it("shows the translated note when the server refuses with images_disabled", async () => {
    vi.spyOn(marketplaceApi, "imageGeneration").mockResolvedValue({ enabled: true });
    vi.spyOn(marketplaceApi, "clusters").mockResolvedValue([PAIR]);
    vi.spyOn(marketplaceApi, "detail").mockResolvedValue({ ...DETAIL, clusters: [PAIR] });
    const refused = Object.assign(new Error("Raw English text from the server"), { status: 403, code: "images_disabled" });
    vi.spyOn(marketplaceApi, "host").mockRejectedValue(refused);
    renderDialog({ repoId: "Qwen/Qwen3-8B" });

    await waitFor(() => expect(screen.getByTestId("host-next")).toBeEnabled());
    await userEvent.click(screen.getByTestId("host-next"));
    await userEvent.click(screen.getByTestId("host-next"));
    await userEvent.click(screen.getByTestId("host-submit"));
    expect(await screen.findByText(/Image generation is turned off in this version/)).toBeInTheDocument();
    expect(screen.queryByText("Raw English text from the server")).not.toBeInTheDocument();
  });
});

describe("HostModelDialog", () => {
  it("does not host a model the cluster's runtime cannot load, and says why before any download", async () => {
    // nvidia/Qwen3.8-Flash-Next-NVFP4: 132.7 GB downloaded to both DGX Sparks, then vLLM did not know its model type.
    vi.spyOn(marketplaceApi, "clusters").mockResolvedValue([PAIR]);
    vi.spyOn(marketplaceApi, "detail").mockResolvedValue({
      ...DETAIL,
      clusters: [PAIR],
      compatibility: {
        [PAIR.environment_id]: {
          status: "cannot_run",
          code: "model_type_unknown",
          message: "This cluster's runtime cannot load this model.",
          model_type: "qwen4_exp",
          architectures: ["Qwen4ExpForConditionalGeneration"],
          model_transformers_version: "5.16.0.dev0",
          vllm_version: "0.27.1",
          transformers_version: "5.14.1",
        },
      },
    });
    const host = vi.spyOn(marketplaceApi, "host");
    renderDialog({ repoId: "nvidia/Qwen3.8-Flash-Next-NVFP4" });

    expect(await screen.findByTestId("host-cannot-run")).toHaveTextContent("Cannot run here");
    const reason = screen.getByTestId(`host-compat-${PAIR.environment_id}`);
    expect(reason).toHaveTextContent('model type "qwen4_exp"');
    expect(reason).toHaveTextContent("Transformers 5.14.1");
    expect(reason).toHaveTextContent("saved with Transformers 5.16.0.dev0");
    await waitFor(() => expect(screen.getByTestId("host-next")).toBeDisabled());
    expect(host).not.toHaveBeenCalled();
  });

  it("warns, and still lets it be hosted, when vLLM has no implementation of the architecture", async () => {
    vi.spyOn(marketplaceApi, "clusters").mockResolvedValue([PAIR]);
    vi.spyOn(marketplaceApi, "detail").mockResolvedValue({
      ...DETAIL,
      clusters: [PAIR],
      compatibility: {
        [PAIR.environment_id]: {
          status: "may_not_run", code: "architecture_not_native", message: null, model_type: "qwen4_exp",
          architectures: ["Qwen4ExpForConditionalGeneration"], model_transformers_version: "5.16.0.dev0",
          vllm_version: "0.26.0", transformers_version: "5.17.0",
        },
      },
    });
    renderDialog({ repoId: "nvidia/Qwen3.8-Flash-Next-NVFP4" });

    expect(await screen.findByTestId("host-may-not-run")).toHaveTextContent("May not run");
    expect(screen.getByTestId(`host-compat-${PAIR.environment_id}`)).toHaveTextContent(
      "vLLM 0.26.0 in this cluster's runtime has no implementation of Qwen4ExpForConditionalGeneration",
    );
    await waitFor(() => expect(screen.getByTestId("host-next")).toBeEnabled());
  });

  it("hosts a Hugging Face model at the size the fit planned, with the suggested settings", async () => {
    vi.spyOn(marketplaceApi, "clusters").mockResolvedValue([PAIR, SMALL]);
    vi.spyOn(marketplaceApi, "detail").mockResolvedValue(DETAIL);
    const host = vi.spyOn(marketplaceApi, "host").mockResolvedValue({
      deployment_id: "dep-1", model_id: "m-1", download: "started", download_error: null,
    });
    const reconcile = vi.spyOn(inferenceApi, "reconcileDeployment").mockResolvedValue({} as InferenceDeployment);
    const { onHosted } = renderDialog({ repoId: "Qwen/Qwen3-8B" });

    // The cluster it fits is chosen; the one it does not fit cannot be.
    expect(await screen.findByText("Shares a GPU")).toBeInTheDocument();
    expect(screen.getByText("Too large")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId("host-gpus-0.25")).toHaveAttribute("aria-pressed", "true"));
    expect(screen.getByText(/The cluster has room for 8 copies/)).toBeInTheDocument();

    await userEvent.click(screen.getByTestId("host-next"));
    // The engine step starts from the suggested settings.
    expect(screen.getByLabelText("Tool calling")).toBeChecked();
    expect(screen.getByTestId("engine-preview")).toHaveTextContent("--tool-call-parser hermes");

    await userEvent.click(screen.getByTestId("host-next"));
    expect(screen.getByTestId("host-name")).toHaveValue("qwen3-8b");
    expect(screen.getByTestId("host-chat-name")).toHaveValue("qwen3-8b");
    expect(screen.getByTestId("host-download-note")).toHaveTextContent("16.4 GB");

    await userEvent.click(screen.getByTestId("host-submit"));
    await waitFor(() => expect(onHosted).toHaveBeenCalledWith("dep-1"));
    expect(host).toHaveBeenCalledWith({
      repo_id: "Qwen/Qwen3-8B",
      environment_id: PAIR.environment_id,
      name: "qwen3-8b",
      alias: "qwen3-8b",
      copies: 1,
      gpus_per_copy: 0.25,
      engine_config: DETAIL.suggested.config,
    });
    expect(reconcile).toHaveBeenCalledWith("dep-1");
  });

  it("taking a whole card gives back the share set for sharing", async () => {
    vi.spyOn(marketplaceApi, "clusters").mockResolvedValue([PAIR]);
    vi.spyOn(marketplaceApi, "detail").mockResolvedValue({ ...DETAIL, clusters: [PAIR] });
    const host = vi.spyOn(marketplaceApi, "host").mockResolvedValue({
      deployment_id: "dep-2", model_id: "m-1", download: "kept", download_error: null,
    });
    vi.spyOn(inferenceApi, "reconcileDeployment").mockResolvedValue({} as InferenceDeployment);
    renderDialog({ repoId: "Qwen/Qwen3-8B" });

    await userEvent.click(await screen.findByTestId("host-gpus-1"));
    await userEvent.click(screen.getByTestId("host-next"));
    await userEvent.click(screen.getByTestId("host-next"));
    await userEvent.click(screen.getByTestId("host-submit"));
    await waitFor(() => expect(host).toHaveBeenCalled());
    const sent = host.mock.calls[0][0];
    expect(sent.gpus_per_copy).toBe(1);
    expect(sent.engine_config.gpu_memory_utilization).toBeUndefined();
  });

  it("says the suggestions follow vLLM's recipe, and applies an opt-in it offers", async () => {
    vi.spyOn(marketplaceApi, "clusters").mockResolvedValue([PAIR]);
    vi.spyOn(marketplaceApi, "detail").mockResolvedValue({
      ...DETAIL,
      clusters: [PAIR],
      recipe: {
        hf_id: "Qwen/Qwen3-8B",
        url: "https://recipes.vllm.ai/Qwen/Qwen3-8B",
        title: "Qwen3",
        min_vllm_version: "0.8.5",
        context_length: 40960,
        config: { tool_call_parser: "hermes" },
        dropped: [],
        opt_in: [
          { name: "text_only", description: "Serve text only", args: ["--language-model-only"], usable: true,
            config: { language_model_only: true } },
          { name: "long_context", description: "YaRN to 131K", args: ["--hf-overrides", "{}"], usable: false, config: {} },
        ],
        hardware: null,
        runtime_too_old: false,
      },
    });
    const host = vi.spyOn(marketplaceApi, "host").mockResolvedValue({
      deployment_id: "dep-4", model_id: "m-1", download: "kept", download_error: null,
    });
    vi.spyOn(inferenceApi, "reconcileDeployment").mockResolvedValue({} as InferenceDeployment);
    renderDialog({ repoId: "Qwen/Qwen3-8B" });

    await screen.findByTestId("host-gpus-0.25");
    await userEvent.click(screen.getByTestId("host-next"));
    const notice = screen.getByTestId("recipe-notice");
    expect(notice).toHaveTextContent("vLLM publishes a recipe for this model");
    expect(notice).toHaveTextContent("YaRN to 131K");
    await userEvent.click(screen.getByTestId("recipe-opt-in-text_only"));
    await userEvent.click(screen.getByTestId("host-next"));
    await userEvent.click(screen.getByTestId("host-submit"));
    await waitFor(() => expect(host).toHaveBeenCalled());
    expect(host.mock.calls[0][0].engine_config).toMatchObject({ language_model_only: true, tool_call_parser: "hermes" });
  });

  it("a share set for one cluster does not ride along onto a whole card on another", async () => {
    const detail: MarketDetail = {
      ...DETAIL,
      fits: {
        [PAIR.environment_id]: fit(),
        [SMALL.environment_id]: fit({
          gpus_per_copy: 1, copies: 1, copies_now: 1, shareable: false, suggested_gpu_memory_utilization: null,
        }),
      },
    };
    vi.spyOn(marketplaceApi, "clusters").mockResolvedValue([PAIR, SMALL]);
    vi.spyOn(marketplaceApi, "detail").mockResolvedValue(detail);
    const host = vi.spyOn(marketplaceApi, "host").mockResolvedValue({
      deployment_id: "dep-5", model_id: "m-1", download: "kept", download_error: null,
    });
    vi.spyOn(inferenceApi, "reconcileDeployment").mockResolvedValue({} as InferenceDeployment);
    renderDialog({ repoId: "Qwen/Qwen3-8B" });

    // A quarter of a card on the pair, then an edit: the suggestions no longer follow.
    await waitFor(() => expect(screen.getByTestId("host-gpus-0.25")).toHaveAttribute("aria-pressed", "true"));
    await userEvent.click(screen.getByTestId("host-next"));
    await userEvent.click(screen.getByLabelText("Tool calling"));
    await userEvent.click(screen.getByRole("button", { name: "Back" }));
    // A whole card on the workstation: the quarter share must not come along.
    await userEvent.click(screen.getByTestId(`host-cluster-${SMALL.environment_id}`));
    await waitFor(() => expect(screen.getByTestId("host-gpus-1")).toHaveAttribute("aria-pressed", "true"));
    await waitFor(() => expect(screen.getByTestId("host-next")).toBeEnabled());
    await userEvent.click(screen.getByTestId("host-next"));
    await userEvent.click(screen.getByTestId("host-next"));
    await userEvent.click(screen.getByTestId("host-submit"));
    await waitFor(() => expect(host).toHaveBeenCalled());
    const sent = host.mock.calls[0][0];
    expect(sent.environment_id).toBe(SMALL.environment_id);
    expect(sent.gpus_per_copy).toBe(1);
    expect(sent.engine_config.gpu_memory_utilization).toBeUndefined();
    expect(sent.engine_config.enable_auto_tool_choice).toBeUndefined();
  });

  it("a cluster that has reported no accelerator still takes a kept model", async () => {
    // The agent has only just joined, or is briefly away: no utilization
    // snapshot yet. A locked dialog that never enables Next would leave the
    // cluster page with no way to deploy at all.
    const quiet: MarketCluster = { ...PAIR, gpu_count: 0, gpu_bytes: null, accelerator: null };
    vi.spyOn(marketplaceApi, "clusters").mockResolvedValue([quiet]);
    const create = vi.spyOn(inferenceApi, "createDeployment").mockResolvedValue({ id: "dep-6" } as InferenceDeployment);
    vi.spyOn(inferenceApi, "reconcileDeployment").mockResolvedValue({} as InferenceDeployment);
    const { onHosted } = renderDialog({ models: [LOCAL], clusterId: PAIR.environment_id, lockCluster: true });

    await userEvent.click(screen.getByTestId("host-kept-local-1"));
    await userEvent.click(screen.getByTestId("host-next"));
    expect(await screen.findByText("No accelerators reported yet")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId("host-gpus-1")).toHaveAttribute("aria-pressed", "true"));
    await waitFor(() => expect(screen.getByTestId("host-next")).toBeEnabled());
    await userEvent.click(screen.getByTestId("host-next"));
    await userEvent.click(screen.getByTestId("host-next"));
    await userEvent.click(screen.getByTestId("host-submit"));
    await waitFor(() => expect(onHosted).toHaveBeenCalledWith("dep-6"));
    expect(create.mock.calls[0][0].spec).toMatchObject({ resources: { replica: { gpus: 1 } } });
  });

  it("a listed model whose files are not on this server says it is downloaded first", async () => {
    // What a takeover leaves: a catalogue entry for a model only the machines
    // have. The wizard said "this server already keeps this model", and the
    // deployment failed on the machines for want of the files.
    const listed: Model = { ...LOCAL, id: "listed-1", display_name: "Qwen3-8B", source: "huggingface", hf_repo_id: "Qwen/Qwen3-8B" };
    vi.spyOn(marketplaceApi, "clusters").mockResolvedValue([PAIR]);
    vi.spyOn(marketplaceApi, "detail").mockResolvedValue({
      ...DETAIL,
      clusters: [PAIR],
      local: { model_id: "listed-1", status: "available", deployments: 0, on_server: false },
    });
    renderDialog({ models: [listed], clusterId: PAIR.environment_id, lockCluster: true });

    await userEvent.click(screen.getByTestId("host-kept-listed-1"));
    await userEvent.click(screen.getByTestId("host-next"));
    await waitFor(() => expect(screen.getByTestId("host-next")).toBeEnabled());
    await userEvent.click(screen.getByTestId("host-next"));
    await userEvent.click(screen.getByTestId("host-next"));
    expect(screen.getByTestId("host-download-note")).toHaveTextContent("16.4 GB");
    expect(screen.queryByText(/already keeps this model/)).not.toBeInTheDocument();
    // Its revision is the catalogue entry's, not one to pick here.
    expect(screen.queryByTestId("host-revision")).not.toBeInTheDocument();
  });

  it("deploys a model the server keeps from a local path, without asking the Hub", async () => {
    vi.spyOn(marketplaceApi, "clusters").mockResolvedValue([PAIR]);
    const detail = vi.spyOn(marketplaceApi, "detail");
    const create = vi.spyOn(inferenceApi, "createDeployment").mockResolvedValue({ id: "dep-3" } as InferenceDeployment);
    vi.spyOn(inferenceApi, "reconcileDeployment").mockResolvedValue({} as InferenceDeployment);
    const { onHosted } = renderDialog({ models: [LOCAL], clusterId: PAIR.environment_id, lockCluster: true });

    await userEvent.click(screen.getByTestId("host-kept-local-1"));
    await userEvent.click(screen.getByTestId("host-next"));
    expect(await screen.findByText(/added from a local path/)).toBeInTheDocument();
    await userEvent.click(screen.getByTestId("host-gpus-2"));
    await userEvent.click(screen.getByTestId("host-next"));
    await userEvent.click(screen.getByTestId("host-next"));
    await userEvent.click(screen.getByTestId("host-submit"));

    await waitFor(() => expect(onHosted).toHaveBeenCalledWith("dep-3"));
    expect(detail).not.toHaveBeenCalled();
    const payload = create.mock.calls[0][0];
    expect(payload).toMatchObject({ environment_id: PAIR.environment_id, model_id: "local-1", name: "my-finetune" });
    expect(payload.spec).toMatchObject({
      resources: { replica: { gpus: 2 } },
      topology: { tensor_parallel_size: 2 },
      service: { alias: "my-finetune" },
    });
  });
});


const MAC: MarketCluster = {
  environment_id: "33333333-3333-3333-3333-333333333333",
  name: "studio",
  status: "ready",
  machines: [],
  vllm_version: null,
  gpu_count: 1,
  gpu_bytes: 68.7e9,
  accelerator: "Apple M5 Pro",
  metal: { working_set_bytes: 55.7e9, unified_bytes: 68.7e9, estimated: false, runtime_version: "0.34.0" },
};

function macFit(share: number, context: number, seqs: number): Fit {
  return fit({
    gpus_per_copy: 1, copies: 1, copies_now: 1, shareable: false, context, max_num_seqs: seqs,
    suggested_gpu_memory_utilization: share,
    metal: { working_set_bytes: 55.7e9, estimated: false, reserve_bytes: 4e9, ceiling_bytes: 51e9, budget_bytes: share * 55.7e9, kv_bytes: 1e9 },
  });
}

const MAC_DETAIL: MarketDetail = {
  ...DETAIL,
  clusters: [MAC],
  cluster_id: MAC.environment_id,
  fits: { [MAC.environment_id]: macFit(0.6557, 32768, 8) },
  suggested: { config: { max_model_len: 32768, max_num_seqs: 8, gpu_memory_utilization: 0.6557 }, reasons: {} },
  metal_policy: {
    allowed_keys: ["max_model_len", "max_num_seqs", "gpu_memory_utilization", "dtype", "tool_call_parser"],
    forced: { enable_prefix_caching: false },
    tool_parsers: ["hermes"],
    reasoning_parsers: ["qwen3"],
  },
};

describe("HostModelDialog on a Mac", () => {
  it("re-plans the share when the longest conversation changes, and shows the plan", async () => {
    vi.spyOn(marketplaceApi, "clusters").mockResolvedValue([MAC]);
    const detail = vi.spyOn(marketplaceApi, "detail").mockImplementation(async (_repo, _cluster, context) =>
      context === 8192
        ? { ...MAC_DETAIL, fits: { [MAC.environment_id]: macFit(0.1234, 8192, 8) } }
        : MAC_DETAIL,
    );
    const host = vi.spyOn(marketplaceApi, "host").mockResolvedValue({
      deployment_id: "dep-m", model_id: "m-1", download: "kept", download_error: null,
    });
    vi.spyOn(inferenceApi, "reconcileDeployment").mockResolvedValue({} as InferenceDeployment);
    renderDialog({ repoId: "Qwen/Qwen3-0.6B" });

    await userEvent.click(await screen.findByTestId("host-next"));
    expect(await screen.findByTestId("mac-fit")).toHaveTextContent("66 %");
    await userEvent.click(within(screen.getByTestId("engine-context").parentElement!).getByRole("combobox"));
    await userEvent.click(screen.getByRole("option", { name: /^8K/ }));

    await waitFor(() => expect(detail).toHaveBeenCalledWith("Qwen/Qwen3-0.6B", MAC.environment_id, 8192, expect.anything()));
    await waitFor(() => expect(screen.getByTestId("mac-fit")).toHaveTextContent("12 %"));
    // The slider text uses the Mac's working set, not its whole memory.
    expect(screen.getByText(/of the 55\.7 GB the Mac offers/)).toBeInTheDocument();
    // vLLM's own version is not shown for a Mac; the Mac runtime's is.
    expect(screen.getByText(/Settings the Mac allows \(\d+, vLLM-Metal 0\.34\.0\)/)).toBeInTheDocument();

    await userEvent.click(screen.getByTestId("host-next"));
    await userEvent.click(screen.getByTestId("host-submit"));
    await waitFor(() => expect(host).toHaveBeenCalled());
    expect(host.mock.calls[0][0].engine_config).toMatchObject({ max_model_len: 8192, gpu_memory_utilization: 0.1234 });
  });
});

describe("HostModelDialog on Ray", () => {
  it("keeps the Linux engine form: nothing refused, vLLM's own flag list, no re-plan", async () => {
    vi.spyOn(marketplaceApi, "clusters").mockResolvedValue([PAIR]);
    const detail = vi.spyOn(marketplaceApi, "detail").mockResolvedValue({ ...DETAIL, clusters: [PAIR] });
    renderDialog({ repoId: "Qwen/Qwen3-8B" });
    await userEvent.click(await screen.findByTestId("host-next"));
    expect(screen.getByText(/All vLLM settings \(\d+, vLLM /)).toBeInTheDocument();
    expect(screen.getByLabelText("8-bit context cache")).toBeEnabled();
    expect(screen.getByLabelText("Skip graph capture")).toBeEnabled();
    expect(screen.getByTestId("engine-preset-long_context")).toBeEnabled();
    expect(screen.queryByTestId("mac-fit")).not.toBeInTheDocument();
    await new Promise((r) => setTimeout(r, 400));
    expect(detail.mock.calls.every((c) => c[3] === undefined)).toBe(true);
  });
});

describe("HostModelDialog beside the server", () => {
  // A one-box: the cluster's only machine runs the server, and the models there leave room.
  function oneBox(room: number): MarketCluster {
    return {
      ...SMALL,
      environment_id: "33333333-3333-3333-3333-333333333333",
      name: "one-box",
      beside_server: { machine: "n-1", room, default_share: 0.8, min_share: 0.1 },
    };
  }
  function detailOn(cluster: MarketCluster): MarketDetail {
    return {
      ...DETAIL,
      clusters: [cluster],
      cluster_id: cluster.environment_id,
      fits: { [cluster.environment_id]: fit({ gpus_per_copy: 1, copies: 1, copies_now: 1, shareable: false }) },
      suggested: { config: { max_model_len: 32768 }, reasons: {} },
    };
  }

  it("says what a whole-card copy gets beside the server, in both steps, and leaves the share to the server", async () => {
    const box = oneBox(0.15);
    vi.spyOn(marketplaceApi, "clusters").mockResolvedValue([box]);
    vi.spyOn(marketplaceApi, "detail").mockResolvedValue(detailOn(box));
    const host = vi.spyOn(marketplaceApi, "host").mockResolvedValue({
      deployment_id: "dep-7", model_id: "m-1", download: "kept", download_error: null,
    });
    vi.spyOn(inferenceApi, "reconcileDeployment").mockResolvedValue({} as InferenceDeployment);
    renderDialog({ repoId: "Qwen/Qwen3-8B" });

    expect(
      await screen.findByText("Beside the server, the models there leave room for 1 copy, with 15% of the accelerator's memory."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/room for 1 copy at this size/)).not.toBeInTheDocument();
    await userEvent.click(screen.getByTestId("host-next"));
    expect(await screen.findByText("Not set: 15% is used, the room left beside the server.")).toBeInTheDocument();
    expect(screen.queryByText("Not set: 80% is used.")).not.toBeInTheDocument();

    await userEvent.click(screen.getByTestId("host-next"));
    await userEvent.click(screen.getByTestId("host-submit"));
    await waitFor(() => expect(host).toHaveBeenCalled());
    const sent = host.mock.calls[0][0];
    expect(sent.gpus_per_copy).toBe(1);
    expect(sent.engine_config.gpu_memory_utilization).toBeUndefined(); // the server writes the room left
  });

  it("counts up to the copies the room holds, and gives each its part at the number set", async () => {
    const box = oneBox(0.25);
    vi.spyOn(marketplaceApi, "clusters").mockResolvedValue([box]);
    vi.spyOn(marketplaceApi, "detail").mockResolvedValue(detailOn(box));
    renderDialog({ repoId: "Qwen/Qwen3-8B" });

    expect(
      await screen.findByText(
        "Beside the server, the models there leave room for up to 2 copies. At the number set here, each gets 25% of the accelerator's memory.",
      ),
    ).toBeInTheDocument();
    const copies = screen.getByTestId("host-copies");
    await userEvent.clear(copies);
    await userEvent.type(copies, "2");
    expect(
      await screen.findByText(
        "Beside the server, the models there leave room for up to 2 copies. At the number set here, each gets 12% of the accelerator's memory.",
      ),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByTestId("host-next"));
    expect(await screen.findByText("Not set: 12% is used, the room left beside the server.")).toBeInTheDocument();
  });

  it("says so when the models beside the server leave less than the least share", async () => {
    const box = oneBox(0.05);
    vi.spyOn(marketplaceApi, "clusters").mockResolvedValue([box]);
    vi.spyOn(marketplaceApi, "detail").mockResolvedValue(detailOn(box));
    renderDialog({ repoId: "Qwen/Qwen3-8B" });

    expect(
      await screen.findByText(
        "Beside the server, the models there leave less than 10% of the accelerator's memory. Stop one of them or lower its share first.",
      ),
    ).toBeInTheDocument();
  });

  it("keeps the cluster's own words where no machine beside the server has a cap", async () => {
    vi.spyOn(marketplaceApi, "clusters").mockResolvedValue([SMALL]);
    vi.spyOn(marketplaceApi, "detail").mockResolvedValue(detailOn(SMALL));
    renderDialog({ repoId: "Qwen/Qwen3-8B" });

    expect(await screen.findByText("The cluster has room for 1 copy at this size.")).toBeInTheDocument();
    await userEvent.click(screen.getByTestId("host-next"));
    expect(await screen.findByText("Not set: 80% is used.")).toBeInTheDocument();
  });
});
