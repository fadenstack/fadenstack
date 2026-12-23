import { describe, expect, it } from "vitest";

import { isChatModel, isPictureRefusal, type ModelAlias } from "./chatTypes";

const model = (alias: string, kind?: string | null): ModelAlias => ({ alias, description: null, enabled: true, kind });

describe("the chat model picker", () => {
  it("offers chat models, and routes that do not say what they are", () => {
    expect(isChatModel(model("qwen2.5-0.5b-instruct", "chat"))).toBe(true);
    expect(isChatModel(model("qwen2.5-0.5b-instruct", null))).toBe(true);
    expect(isChatModel(model("older-route"))).toBe(true);
  });

  it("leaves out embedding and rerank models, which fail on the first message", () => {
    expect(isChatModel(model("qwen3-embedding-0.6b", "embeddings"))).toBe(false);
    expect(isChatModel(model("qwen3-reranker", "scoring"))).toBe(false);
  });
});

describe("an engine's refusal of a picture", () => {
  it("is read from the engine's own words, as the gateway passes them on", () => {
    const said =
      'upstream 400: {"object":"error","message":"Message: qwen2.5-0.5b-instruct is not a multimodal model, ' +
      "Internal exception: ray.llm._internal.serve.core.configs.openai_api_models.OpenAIHTTPException " +
      '(Request ID: 0b6f1c2e-9d4a-4c3e-8f21-5a7d9e0c1b2a)","type":"BadRequestError","code":400}';
    expect(isPictureRefusal(said)).toBe(true);
  });

  it("is not any other failure", () => {
    expect(isPictureRefusal("upstream 400: max_tokens must be at least 1")).toBe(false);
    expect(isPictureRefusal("Model is not reachable")).toBe(false);
    expect(isPictureRefusal(null)).toBe(false);
    expect(isPictureRefusal(undefined)).toBe(false);
  });
});
