/**
 * Copying out of an answer: what the clipboard gets, the mark on the HTML, and what the button says.
 */
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { cleanHtml, CopyableAnswer, CopyButton, markHtml, tableText, writeClipboard } from "./copy";
import Markdown from "./Markdown";

const RECEIPT = "6f1c2b9e-1111-4222-8333-000000000001";
const LABEL = "AI-generated";

/** What the browser's clipboard was given, one entry per copy. */
let copies: Record<string, string>[] = [];

function readBlob(blob: Blob): Promise<string> {
  return new Promise((resolve) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.readAsText(blob);
  });
}

class FakeClipboardItem {
  constructor(readonly parts: Record<string, Blob>) {}
}

/** The browser's clipboard: *write* for text and HTML, *writeText* for text. Undefined: a page on plain HTTP. */
function withClipboard(clipboard: { write?: unknown; writeText?: unknown } | undefined) {
  Object.defineProperty(navigator, "clipboard", { value: clipboard, configurable: true });
}

const write = vi.fn(async (items: FakeClipboardItem[]) => {
  const entry: Record<string, string> = {};
  for (const [type, blob] of Object.entries(items[0].parts)) entry[type] = await readBlob(blob);
  copies.push(entry);
});
const writeText = vi.fn(async (text: string) => {
  copies.push({ "text/plain": text });
});

/** The older way: the browser fires its copy event and takes what a listener hands over. */
function withCopyCommand(works: boolean) {
  const run = vi.fn(() => {
    if (!works) return false;
    const entry: Record<string, string> = {};
    const event = new Event("copy", { bubbles: true, cancelable: true });
    Object.defineProperty(event, "clipboardData", {
      value: { setData: (type: string, data: string) => (entry[type] = data) },
    });
    document.body.dispatchEvent(event);
    copies.push(entry);
    return true;
  });
  Object.defineProperty(document, "execCommand", { value: run, configurable: true });
  return run;
}

beforeEach(() => {
  copies = [];
  write.mockClear();
  writeText.mockClear();
  vi.stubGlobal("ClipboardItem", FakeClipboardItem);
  withClipboard({ write, writeText });
  withCopyCommand(false);
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

function rendered(markdown: string): HTMLElement {
  return render(
    <CopyableAnswer receiptId={RECEIPT}>
      <Markdown>{markdown}</Markdown>
    </CopyableAnswer>,
  ).container;
}

/** Presses a button and waits for its copy. */
async function press(button: HTMLElement) {
  await act(async () => {
    fireEvent.click(button);
    await new Promise((resolve) => setTimeout(resolve, 20));
  });
}

describe("cleanHtml", () => {
  it("keeps what an answer is made of, and nothing of the page's", () => {
    const html = cleanHtml(
      rendered(
        "## Plan\n\nA **bold** and *soft* ~~old~~ `x < 1` [site](https://example.com/a?b=1&c=2).\n\n" +
          "3. three\n4. four\n\n- [x] done\n- [ ] open\n\n> quoted\n\n```python\nprint('a & b')\n```\n\n" +
          "| n | v |\n|:--|--:|\n| a | 1 |\n",
      ),
    );

    expect(html).toContain("<h2>Plan</h2>");
    expect(html).toContain("<strong>bold</strong>");
    expect(html).toContain("<em>soft</em>");
    expect(html).toContain("<del>old</del>");
    expect(html).toContain("<code>x &lt; 1</code>");
    expect(html).toContain('<a href="https://example.com/a?b=1&amp;c=2">site</a>');
    expect(html).toContain('<ol start="3">');
    expect(html).toContain("☑ ");
    expect(html).toContain("☐ ");
    expect(html).toContain("<blockquote>");
    expect(html).toMatch(/<pre><code>print\(&#39;a &amp; b&#39;\)\s*<\/code><\/pre>/);
    expect(html).toContain('<td style="text-align:right">1</td>');
    expect(html).not.toMatch(/class=|<button|<svg|<span|Copy|python/);
  });

  it("leaves out raw HTML a model wrote, scripts and addresses of other kinds", () => {
    const html = cleanHtml(
      rendered(
        '<img src="https://evil.example/p.png" onerror="alert(1)">\n\n<script>alert(1)</script>\n\n' +
          "[a](javascript:alert(1)) [b](/relative) [c](mailto:x@example.com)\n\n![chart](https://evil.example/leak?q=1)",
      ),
    );
    const parsed = new DOMParser().parseFromString(html, "text/html");

    expect(parsed.querySelector("img, script, [onerror]")).toBeNull();
    expect([...parsed.querySelectorAll("a")].map((a) => a.getAttribute("href"))).toEqual(["mailto:x@example.com"]);
    expect(parsed.body.textContent).toContain("chart (evil.example)");
  });
});

describe("markHtml", () => {
  it("marks one element around the HTML with the receipt's id", () => {
    expect(markHtml("<p>One</p>\n<p>Two</p>", RECEIPT, LABEL)).toBe(
      `<div data-ai-generated="${RECEIPT}" title="AI-generated ${RECEIPT}"><p>One</p>\n<p>Two</p></div>`,
    );
  });

  it("marks one paragraph inside it", () => {
    expect(markHtml("<p>One</p>", RECEIPT, LABEL)).toBe(
      `<p><span data-ai-generated="${RECEIPT}" title="AI-generated ${RECEIPT}">One</span></p>`,
    );
  });

  it.each([null, undefined, "", "tmp-1", 'x" onload="y'])("says only that it is AI-generated without a receipt (%s)", (id) => {
    expect(markHtml("<p>One</p>", id, LABEL)).toBe('<p><span data-ai-generated="true" title="AI-generated">One</span></p>');
  });
});

describe("tableText", () => {
  it("is tab-separated, the header first, each cell on one line", () => {
    const table = rendered("| a | b |\n|---|---|\n| **1** | x<br>y |\n| `2` |  |\n").querySelector("table")!;
    table.rows[1].cells[1].textContent = "two\nlines\tand a tab";
    expect(tableText(table)).toBe("a\tb\n1\ttwo lines and a tab\n2\t");
  });
});

describe("writeClipboard", () => {
  const content = { text: "**a**", html: "<b>a</b>" };

  it("gives the browser text and HTML at once", async () => {
    expect(await writeClipboard(content)).toBe("copied");
    expect(copies).toEqual([{ "text/plain": "**a**", "text/html": "<b>a</b>" }]);
  });

  it("uses the older way on a page without a clipboard (plain HTTP)", async () => {
    withClipboard(undefined);
    withCopyCommand(true);
    expect(await writeClipboard(content)).toBe("copied");
    expect(copies).toEqual([{ "text/plain": "**a**", "text/html": "<b>a</b>" }]);
    expect(document.querySelectorAll("body > span")).toHaveLength(0);
  });

  it("uses the older way when the browser refuses the new one", async () => {
    write.mockRejectedValueOnce(new Error("NotAllowedError"));
    withCopyCommand(true);
    expect(await writeClipboard(content)).toBe("copied");
    expect(copies).toEqual([{ "text/plain": "**a**", "text/html": "<b>a</b>" }]);
  });

  it("says so when the browser takes the text only", async () => {
    vi.stubGlobal("ClipboardItem", undefined);
    expect(await writeClipboard(content)).toBe("text");
    expect(copies).toEqual([{ "text/plain": "**a**" }]);
  });

  it("says so when the browser takes nothing", async () => {
    withClipboard(undefined);
    expect(await writeClipboard(content)).toBe("failed");
    expect(await writeClipboard({ text: "a" })).toBe("failed");
    withClipboard({ write: vi.fn().mockRejectedValue(new Error()), writeText: vi.fn().mockRejectedValue(new Error()) });
    expect(await writeClipboard(content)).toBe("failed");
    expect(copies).toEqual([]);
  });

  it("gives the person's own selection back", async () => {
    withClipboard(undefined);
    withCopyCommand(true);
    const { container } = render(<p>selected words</p>);
    document.getSelection()!.selectAllChildren(container.querySelector("p")!);
    await writeClipboard(content);
    expect(document.getSelection()!.toString()).toBe("selected words");
  });
});

describe("the copy button", () => {
  it("says what happened, and then nothing again", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    render(<CopyButton label="Copy" content={() => ({ text: "a" })} />);
    expect(screen.getByRole("status")).toBeEmptyDOMElement();

    await press(screen.getByRole("button", { name: "Copy" }));
    expect(screen.getByRole("status")).toHaveTextContent("Copied");
    act(() => void vi.advanceTimersByTime(3000));
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
  });

  it("does not say that a formatted copy worked when only the text went", async () => {
    vi.stubGlobal("ClipboardItem", undefined);
    render(<CopyButton label="Copy" content={() => ({ text: "a", html: "<p>a</p>" })} />);
    await press(screen.getByRole("button", { name: "Copy" }));
    expect(screen.getByRole("status")).toHaveTextContent("Copied as plain text only, without formatting");
  });

  it("says that nothing was copied when the browser refused", async () => {
    withClipboard(undefined);
    render(<CopyButton label="Copy" content={() => ({ text: "a" })} />);
    await press(screen.getByRole("button", { name: "Copy" }));
    expect(screen.getByRole("status")).toHaveTextContent("Not copied: the browser refused");
  });
});

describe("code blocks and tables of an answer", () => {
  it("copies code as it is, without a mark and without the last line's end", async () => {
    rendered("```bash\nls -l\nrm x\n```\n");
    expect(screen.getByText("bash")).toBeInTheDocument();
    await press(screen.getByRole("button", { name: "Copy code" }));
    expect(copies).toEqual([{ "text/plain": "ls -l\nrm x" }]);
  });

  it("copies a table tab-separated, and as HTML with the answer's mark", async () => {
    rendered("| a | b |\n|---|---|\n| 1 | 2 |\n");
    await press(screen.getByRole("button", { name: "Copy table" }));
    const [copy] = copies;
    expect(copy["text/plain"]).toBe("a\tb\n1\t2");
    const marked = new DOMParser().parseFromString(copy["text/html"], "text/html").querySelector("[data-ai-generated]")!;
    expect(marked.getAttribute("data-ai-generated")).toBe(RECEIPT);
    expect(marked.getAttribute("title")).toBe(`AI-generated ${RECEIPT}`);
    expect(marked.querySelectorAll("table tr")).toHaveLength(2);
  });

  it("has no button on a block still being written, and one once the next has begun", () => {
    const answer = (text: string) => (
      <CopyableAnswer receiptId={null}>
        <Markdown streaming>{text}</Markdown>
      </CopyableAnswer>
    );
    const { rerender } = render(answer("```js\nlet a"));
    expect(screen.queryByRole("button")).toBeNull();
    rerender(answer("```js\nlet a = 1\n```\n\nThen"));
    expect(screen.getByRole("button", { name: "Copy code" })).toBeInTheDocument();
  });

  it("has none outside an answer", () => {
    const { container } = render(<Markdown>{"```js\nlet a\n```\n\n| a |\n|---|\n| 1 |\n"}</Markdown>);
    expect(within(container).queryByRole("button")).toBeNull();
  });
});
