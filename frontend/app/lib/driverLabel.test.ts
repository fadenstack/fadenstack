import { expect, it } from "vitest";

import { driverLabel } from "./driverLabel";

it.each([
  ["vllm-metal", "Mac (vLLM Metal)"],
  ["ray", "Ray"],
  ["custom", "custom"],
])("displays the label for driver %s", (key, label) => {
  expect(driverLabel(key)).toBe(label);
});
