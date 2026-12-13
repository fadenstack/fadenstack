/**
 * The copy button under a reply: the reply as it is stored, and as HTML with its mark.
 */
import { act, fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const copied = vi.hoisted(() => ({ contents: [] as { text: string; html?: string }[] }));

vi.mock("~/components/markdown/copy", async (importOriginal) => {
  const real = await importOriginal<typeof import("~/components/markdown/copy")>();
  return {
    ...real,
    CopyButton: ({ label, content }: { label: string; content: () => { text: string; html?: string } | null }) => (
      <button type="button" aria-label={label} onClick={() => copied.contents.push(content()!)} />
    ),
  };
});

import MessageBubble from "./MessageBubble";

const RECEIPT = "6f1c2b9e-1111-4222-8333-000000000001";
const ANSWER = "# Result\n\nIt is **42**.\n";

async function copy() {
  await act(async () => void fireEvent.click(screen.getByRole("button", { name: "Copy" })));
  return copied.contents.at(-1)!;
}

beforeEach(() => {
  copied.contents = [];
});

describe("copying a reply", () => {
  it("takes its text as it is stored, and its HTML marked with its receipt", async () => {
    render(<MessageBubble role="assistant" content={ANSWER} receiptId={RECEIPT} reasoning="Let me think." />);

    const { text, html } = await copy();

    expect(text).toBe(ANSWER);
    const mark = new DOMParser().parseFromString(html!, "text/html").querySelector("[data-ai-generated]")!;
    expect(mark.getAttribute("data-ai-generated")).toBe(RECEIPT);
    expect(mark.querySelector("h1")?.textContent).toBe("Result");
    expect(mark.querySelector("strong")?.textContent).toBe("42");
    expect(html).not.toContain("Let me think");
  });

  it.each([
    ["from before receipts", {}],
    ["stopped", { stopped: true, status: "stopped" as const }],
    ["failed after its first words", { status: "failed" as const }],
  ])("marks a reply without a receipt all the same: %s", async (_why, props) => {
    render(<MessageBubble role="assistant" content={ANSWER} {...props} />);
    const { html } = await copy();
    expect(html).toContain('data-ai-generated="true" title="AI-generated"');
  });

  it.each([
    ["a refused reply", <MessageBubble role="assistant" content="" status="blocked_output" notice="No." />],
    ["a reply still being written", <MessageBubble role="assistant" content="Half" streaming />],
    ["a person's own message", <MessageBubble role="user" content="Hi" />],
  ])("is not offered on %s", (_what, bubble) => {
    render(bubble);
    expect(screen.queryByRole("button", { name: "Copy" })).toBeNull();
  });
});
