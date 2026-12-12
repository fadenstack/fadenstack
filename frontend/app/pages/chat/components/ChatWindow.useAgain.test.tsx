/**
 * "Use again" on an own message: its text goes into the message box, and from there as a new message.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { chatApi } from "~/api/chatClient";
import type { ChatMessage } from "~/api/chatTypes";

const hook = vi.hoisted(() => ({ messages: [] as ChatMessage[], send: vi.fn() }));

vi.mock("../hooks/useChatStream", () => ({
  useChatStream: () => ({
    messages: hook.messages,
    streamingContent: "",
    streamingUsage: null,
    isStreaming: false,
    isLoading: false,
    error: null,
    errorInfo: null,
    pendingApproval: null,
    answerApproval: vi.fn(),
    toolNotices: [],
    streamingNotes: [],
    getReplyNotes: () => [],
    getResponseMs: () => null,
    context: null,
    olderNote: null,
    send: hook.send,
    retry: vi.fn(),
    stop: vi.fn(),
    loadHistory: vi.fn(),
  }),
}));

import ChatWindow from "./ChatWindow";

function message(id: string, role: ChatMessage["role"], content: string, more: Partial<ChatMessage> = {}): ChatMessage {
  return {
    id, session_id: "s1", role, content, content_parts: null, tool_call_json: null, model_alias: "m",
    provider_instance_id: null, token_estimate: null, trace_id: null, created_at: "2026-09-30T12:00:00Z",
    status: "complete", ...more,
  };
}

function renderChat() {
  render(
    <MemoryRouter initialEntries={["/chat/s1"]}>
      <Routes>
        <Route
          path="/chat/:sessionId?"
          element={
            <ChatWindow
              sessionId="s1" selectedModel="m" onModelChange={() => {}} onSessionCreated={() => {}}
              onSessionUpdated={() => {}} onToggleSidebar={() => {}} sidebarOpen languages={[]} language="en"
              onLanguageChange={() => {}} isSuperuser={false} onToolsToggle={() => {}} toolsOpen={false}
            />
          }
        />
      </Routes>
    </MemoryRouter>,
  );
  return screen.getByPlaceholderText(/message/i) as HTMLTextAreaElement;
}

const buttons = () => screen.queryAllByRole("button", { name: "Use again" });

describe("ChatWindow: use a message again", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    vi.spyOn(chatApi, "listModels").mockResolvedValue([]);
    vi.spyOn(chatApi, "getSummary").mockResolvedValue(null);
    hook.send.mockReset();
    hook.messages = [
      message("u1", "user", "**List** the ports\nof `web`"),
      message("a1", "assistant", "80 and 443"),
      message("u2", "user", "And of db?"),
      message("a2", "assistant", "5432"),
    ];
  });

  it("puts the text back as it was written, ready to be changed and sent as a new message", async () => {
    const box = renderChat();
    expect(buttons()).toHaveLength(2); // the own messages, not the replies
    fireEvent.click(buttons()[0]);
    const text = "**List** the ports\nof `web`";
    expect(box.value).toBe(text);
    await waitFor(() => expect(document.activeElement).toBe(box));
    expect(box.selectionStart).toBe(text.length);

    fireEvent.change(box, { target: { value: `${text} and mail` } });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(hook.send).toHaveBeenCalledWith(`${text} and mail`, "m", [], [], undefined);
    expect(screen.getAllByText(/the ports/)).toHaveLength(1);
  });

  it("keeps what is typed in the box, and adds the same text once", () => {
    const box = renderChat();
    fireEvent.change(box, { target: { value: "Briefly, please. " } });
    fireEvent.click(buttons()[1]);
    expect(box.value).toBe("Briefly, please.\n\nAnd of db?");
    fireEvent.click(buttons()[1]);
    expect(box.value).toBe("Briefly, please.\n\nAnd of db?");
  });

  it("adds a short text to words that only end with the same letters", () => {
    hook.messages = [message("u1", "user", "ok")];
    const box = renderChat();
    fireEvent.change(box, { target: { value: "look" } });
    fireEvent.click(buttons()[0]);
    expect(box.value).toBe("look\n\nok");
    fireEvent.click(buttons()[0]);
    expect(box.value).toBe("look\n\nok");
  });

  it("adds the same text once to an empty box", () => {
    const box = renderChat();
    fireEvent.click(buttons()[1]);
    fireEvent.click(buttons()[1]);
    expect(box.value).toBe("And of db?");
  });

  it("is not there for a refused message or one without text", () => {
    hook.messages = [
      message("u1", "user", "", { status: "blocked_input", notice: "Not allowed here." }),
      message("u2", "user", ""),
    ];
    renderChat();
    expect(buttons()).toHaveLength(0);
  });
});
