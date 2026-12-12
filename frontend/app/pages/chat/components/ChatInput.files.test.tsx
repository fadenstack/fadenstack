/**
 * Files dropped on the chat or pasted into the message box: they go where the paper clip's go.
 */
import { act, createEvent, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { chatApi } from "~/api/chatClient";
import ChatInput from "./ChatInput";

const notes = new File(["a"], "notes.pdf", { type: "application/pdf" });
const screenshot = new File(["b"], "image.png", { type: "image/png" });

/** What a drag or a paste brings, as far as the composer reads it. */
function bringing(files: File[], { text = "", folder = false } = {}) {
  return {
    types: [...(text ? ["text/plain"] : []), ...(files.length ? ["Files"] : [])],
    items: [
      ...(text ? [{ kind: "string", getAsFile: () => null }] : []),
      ...files.map((file) => ({
        kind: "file",
        getAsFile: () => file,
        webkitGetAsEntry: () => ({ isDirectory: folder }),
      })),
    ],
    getData: (type: string) => (type === "text/plain" ? text : ""),
    dropEffect: "none",
  };
}

function renderInput(props: { streaming?: boolean; disabled?: boolean } = {}) {
  const onSend = vi.fn();
  render(
    <MemoryRouter>
      <div data-testid="beside">messages</div>
      <div className="MuiModal-root" data-testid="dialog" />
      <div data-testid="own-zone" onDragOver={(e) => e.preventDefault()} onDrop={(e) => e.preventDefault()} />
      <ChatInput onSend={onSend} selectedModel="m" onModelChange={() => {}} autoFocus={false} {...props} />
    </MemoryRouter>,
  );
  return { onSend, box: screen.getByRole("textbox") as HTMLTextAreaElement };
}

/** Drops (or drags) on *target*, and says whether the page kept the browser from acting on it itself. */
function drag(kind: "dragOver" | "drop", target: HTMLElement, dataTransfer: ReturnType<typeof bringing>) {
  const event = createEvent[kind](target, { dataTransfer });
  fireEvent(target, event);
  return event.defaultPrevented;
}

describe("ChatInput files", () => {
  beforeEach(() => {
    vi.spyOn(chatApi, "listModels").mockResolvedValue([]);
  });

  it("takes files dropped anywhere on the page, and sends them with the text", () => {
    const { onSend, box } = renderInput();
    expect(drag("drop", screen.getByTestId("beside"), bringing([notes]))).toBe(true);
    drag("drop", box, bringing([screenshot]));
    expect(screen.getByText("notes.pdf")).toBeInTheDocument();
    expect(document.activeElement).toBe(box);

    fireEvent.change(box, { target: { value: "read this" } });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onSend).toHaveBeenCalledWith("read this", [notes, screenshot]);
  });

  it("says where files go while they are over the page, and until they leave it", () => {
    vi.useFakeTimers();
    try {
      renderInput();
      expect(screen.queryByText("Drop to attach")).toBeNull();
      const data = bringing([notes]);
      drag("dragOver", screen.getByTestId("beside"), data);
      expect(screen.getByText("Drop to attach")).toBeInTheDocument();
      expect(data.dropEffect).toBe("copy");
      // The browser repeats the event while the files are over the page.
      act(() => void vi.advanceTimersByTime(600));
      drag("dragOver", screen.getByTestId("beside"), data);
      act(() => void vi.advanceTimersByTime(600));
      expect(screen.getByText("Drop to attach")).toBeInTheDocument();
      act(() => void vi.advanceTimersByTime(200));
      expect(screen.queryByText("Drop to attach")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("leaves text that is dragged to the browser", () => {
    const { box } = renderInput();
    expect(drag("dragOver", box, bringing([], { text: "a passage" }))).toBe(false);
    expect(drag("drop", box, bringing([], { text: "a passage" }))).toBe(false);
  });

  it("takes no folder", () => {
    renderInput();
    expect(drag("drop", screen.getByTestId("beside"), bringing([new File([], "Reports")], { folder: true }))).toBe(true);
    expect(screen.queryByText("Reports")).toBeNull();
  });

  it.each([{ streaming: true }, { disabled: true }])("takes none while the paper clip is off (%o)", (props) => {
    const { box } = renderInput(props);
    const data = bringing([notes]);
    expect(drag("dragOver", screen.getByTestId("beside"), data)).toBe(true);
    expect(data.dropEffect).toBe("none");
    expect(screen.queryByText("Drop to attach")).toBeNull();
    // The browser still does not open the file in the chat's place.
    expect(drag("drop", screen.getByTestId("beside"), data)).toBe(true);
    fireEvent.paste(box, { clipboardData: bringing([screenshot]) });
    expect(screen.queryByText("notes.pdf")).toBeNull();
    expect(screen.queryByText("image.png")).toBeNull();
  });

  it("takes none that are dropped on a dialog or on another part that takes files", () => {
    renderInput();
    expect(drag("drop", screen.getByTestId("dialog"), bringing([notes]))).toBe(true);
    drag("drop", screen.getByTestId("own-zone"), bringing([notes]));
    expect(screen.queryByText("notes.pdf")).toBeNull();
  });

  it("takes a pasted screenshot and copied files", () => {
    const { box } = renderInput();
    fireEvent.paste(box, { clipboardData: bringing([screenshot]) });
    expect(screen.getByText("image.png")).toBeInTheDocument();
    // macOS adds the file's name as text.
    fireEvent.paste(box, { clipboardData: bringing([notes], { text: "notes.pdf" }) });
    expect(screen.getByText("notes.pdf")).toBeInTheDocument();
  });

  it("pastes the text where a program adds a picture of it", () => {
    const { box } = renderInput();
    const event = createEvent.paste(box, { clipboardData: bringing([screenshot], { text: "1\t2\n3\t4" }) });
    fireEvent(box, event);
    expect(event.defaultPrevented).toBe(false);
    expect(screen.queryByText("image.png")).toBeNull();
  });
});
