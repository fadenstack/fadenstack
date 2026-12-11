/**
 * While a reply streams, someone with the debug panel (chat.debug:read) can
 * open its live steps from the reply itself.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import MessageBubble from "./MessageBubble";

const NAME = "Watch this request's steps live";

describe("the streaming reply's live steps button", () => {
  it("opens the debug panel on the reply's trace", () => {
    const onDebugClick = vi.fn();
    render(
      <MessageBubble role="assistant" content="Thinking about" streaming traceId="trace-1" canDebug onDebugClick={onDebugClick} />,
    );

    fireEvent.click(screen.getByRole("button", { name: NAME }));

    expect(onDebugClick).toHaveBeenCalledWith("trace-1");
  });

  it.each([
    ["without the permission", { canDebug: false, traceId: "trace-1" }],
    ["before the gateway named the trace", { canDebug: true, traceId: null }],
  ])("is not there %s", (_case, props) => {
    render(<MessageBubble role="assistant" content="Thinking about" streaming onDebugClick={vi.fn()} {...props} />);

    expect(screen.queryByRole("button", { name: NAME })).toBeNull();
  });

  it("is not there once the reply is complete", () => {
    render(<MessageBubble role="assistant" content="Done." traceId="trace-1" canDebug onDebugClick={vi.fn()} />);

    expect(screen.queryByRole("button", { name: NAME })).toBeNull();
  });
});
