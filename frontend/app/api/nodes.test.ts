import { describe, expect, it } from "vitest";

import { responseErrorText } from "./nodes";

describe("responseErrorText", () => {
  it("reads a refusal's sentence", () => {
    expect(responseErrorText('{"detail":"gpu-01 is still draining: 2 copies left."}')).toBe(
      "gpu-01 is still draining: 2 copies left.",
    );
  });

  it("keeps any other body as it came", () => {
    const plan = '{"detail":{"message":"x","plan":{}}}';
    expect(responseErrorText(plan)).toBe(plan);
    expect(responseErrorText("Bad Gateway")).toBe("Bad Gateway");
  });
});
