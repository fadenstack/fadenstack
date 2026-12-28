
/** The decision list picks up new decisions without a reload. */
import { act, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { agentsApi } from "~/api/agents";
import { governanceApi, type PolicyDecision } from "~/api/governance";
import { renderPage } from "~/test/renderPage";

import { DecisionsTable } from "./DecisionsTable";

const DECISION: PolicyDecision = {
  id: "d-1",
  user_id: null,
  agent_id: null,
  session_id: null,
  request_id: null,
  stage: "input",
  outcome: "blocked",
  policy_id: null,
  category: null,
  message: "First refusal",
  check: null,
  content_hmac: null,
  tool_id: null,
  created_at: "2026-12-26T08:00:00Z",
};

/** Let the timers run on, and the requests they start settle. */
async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

describe("DecisionsTable, refreshing on its own", () => {
  beforeEach(() => vi.useFakeTimers({ shouldAdvanceTime: true }));
  afterEach(() => vi.useRealTimers());

  it("lists the decisions again every thirty seconds", async () => {
    const list = vi.spyOn(governanceApi, "decisions").mockResolvedValue([DECISION]);
    vi.spyOn(agentsApi, "list").mockResolvedValue([]);
    vi.spyOn(agentsApi, "namePrincipals").mockResolvedValue([]);
    renderPage(<DecisionsTable />);
    await screen.findByText("First refusal");
    const first = list.mock.calls.length;

    list.mockResolvedValue([DECISION, { ...DECISION, id: "d-2", message: "Second refusal" }]);
    await advance(30_100);
    expect(list.mock.calls.length).toBeGreaterThan(first);
    expect(await screen.findByText("Second refusal")).toBeInTheDocument();
  });
});
