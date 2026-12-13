/**
 * "Retry" under a failed reply: a tool that must ask waits for the person there too, and what the gateway says
 * about the answer (no AI mark, its receipt) reaches the page.
 */
import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { chatApi } from "~/api/chatClient";
import type { ChatMessage, ChatSession } from "~/api/chatTypes";
import ChatWindow from "./ChatWindow";

function message(id: string, role: ChatMessage["role"], content: string, more: Partial<ChatMessage> = {}): ChatMessage {
  return {
    id, session_id: "s1", role, content, content_parts: null, tool_call_json: null, model_alias: "m",
    provider_instance_id: null, token_estimate: null, trace_id: null, created_at: "2026-09-30T12:00:00Z",
    status: "complete", ...more,
  };
}

const event = (name: string, value: object) =>
  `event: faden\ndata: ${JSON.stringify({ type: "CUSTOM", name, value })}\n\n`;
const says = (content: string) => `data: ${JSON.stringify({ choices: [{ delta: { content } }] })}\n\n`;

describe("ChatWindow: trying a reply again", () => {
  let send!: (text: string) => void;
  let end!: () => void;

  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    vi.spyOn(chatApi, "listModels").mockResolvedValue([]);
    vi.spyOn(chatApi, "getSummary").mockResolvedValue(null);
    vi.spyOn(chatApi, "streamStatus").mockResolvedValue({ active: false });
    vi.spyOn(chatApi, "getSession").mockResolvedValue({ id: "s1" } as ChatSession);
    vi.spyOn(chatApi, "listMessages").mockResolvedValue([
      message("u1", "user", "Open an issue"), message("t1", "assistant", "", { status: "failed", error: "Timed out." }),
    ]);
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        const encoder = new TextEncoder();
        send = (text) => controller.enqueue(encoder.encode(text));
        end = () => controller.close();
      },
    });
    vi.stubGlobal("fetch", vi.fn(async (url: string) =>
      String(url).endsWith("/sessions/s1/turns/t1/retry")
        ? new Response(body, { status: 200, headers: { "x-faden-turn-id": "t2" } })
        : new Response("{}", { status: 404 }),
    ));
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("asks before a tool runs, and goes on with the answer", async () => {
    const answered = vi.spyOn(chatApi, "answerApproval").mockResolvedValue(undefined as never);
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
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));

    await act(async () => send(event("faden.unmarked", { reason: "allowed-by-administrator" })));
    await act(async () => send(event("faden.approval_required", {
      approvalId: "a1", toolCallName: "create_issue", message: "Needs your OK.", timeoutS: 300, arguments: "{}",
    })));
    expect(await screen.findByTestId("tool-approval")).toHaveTextContent("create_issue wants to run");
    expect(screen.getByTestId("tool-notices")).toHaveTextContent(/carries no mark|unmarked_notice/);

    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    expect(answered).toHaveBeenCalledWith("a1", true);
    await act(async () => {
      send(says("Opened."));
      send("data: [DONE]\n\n");
      end();
    });
    expect(await screen.findByText("Opened.")).toBeInTheDocument();
    expect(screen.queryByTestId("tool-approval")).toBeNull();
    expect(screen.queryByText("Timed out.")).toBeNull();
  });
});
