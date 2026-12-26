/**
 * An agent's activity names nobody but the viewer: figures about fewer than k people are hidden (and a day
 * about fewer is a gap), and another person's event shows no name (M02, M04).
 */
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { agentsApi, type AgentUsage, type ClientEvent } from "~/api/agents";
import { getAppTheme } from "~/theme";
import { agentFixture } from "~/test/agentFixtures";

import { AgentActivityPanel } from "./AgentActivityPanel";

vi.mock("~/api/agents", async (importOriginal) => {
  const actual = await importOriginal<typeof import("~/api/agents")>();
  return {
    ...actual,
    agentsApi: {
      ...actual.agentsApi,
      usage: vi.fn(),
      eventCounts: vi.fn(),
      events: vi.fn(),
      signIns: vi.fn(),
      namePrincipals: vi.fn(),
    },
  };
});

// The chart is MUI's; what goes into it is the panel's (a gap is null, never 0).
vi.mock("~/components/dashboard/TimeSeriesChart", () => ({
  default: ({ ariaLabel, series }: { ariaLabel: string; series: { id: string; data: (number | null)[] }[] }) => (
    <div role="img" aria-label={ariaLabel} data-series={JSON.stringify(series.map((s) => s.data))} />
  ),
}));

const api = vi.mocked(agentsApi);

function show() {
  return render(
    <ThemeProvider theme={getAppTheme("light")}>
      <AgentActivityPanel agent={agentFixture()} />
    </ThemeProvider>,
  );
}

function usage(overrides: Partial<AgentUsage> = {}): AgentUsage {
  return {
    requests: 40,
    errors: 1,
    prompt_tokens: 1000,
    completion_tokens: 500,
    total_tokens: 1500,
    users: 6,
    conversations: 9,
    by_day: [],
    ...overrides,
  };
}

function event(overrides: Partial<ClientEvent> = {}): ClientEvent {
  return {
    id: "e-1",
    type: "tool.executed",
    user_id: null,
    device_id: null,
    conversation_id: null,
    data: { tool: "read_range", outcome: "ok" },
    occurred_at: "2026-10-28T10:00:00Z",
    created_at: "2026-10-28T10:00:00Z",
    ...overrides,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  api.usage.mockResolvedValue(usage());
  api.eventCounts.mockResolvedValue({
    min_group_size: 5,
    kinds: [],
    by_day: [],
    totals: {},
    days_left_out: { under_k: 0, not_counted: 0, open: 0, gone: 0 },
  });
  api.events.mockResolvedValue([]);
  api.signIns.mockResolvedValue([]);
  api.namePrincipals.mockResolvedValue([{ type: "user", id: "u-me", label: "me@plant.example" }]);
});

describe("an agent's activity", () => {
  it("shows the days of k people or more, the others as gaps, and says why", async () => {
    api.usage.mockResolvedValue(
      usage({
        min_group_size: 5,
        users: 6,
        by_day: [
          { day: "2026-10-26", requests: 30, total_tokens: 900, suppressed: false, state: "shown" },
          { day: "2026-10-27", requests: null, total_tokens: null, suppressed: true, state: "under_k" },
          { day: "2026-10-28", requests: null, total_tokens: null, suppressed: true, state: "open" },
        ],
        days_left_out: { under_k: 1, not_counted: 0, open: 1, gone: 0 },
      }),
    );
    const { container } = show();

    const chart = await screen.findByRole("img");
    expect(JSON.parse(chart.getAttribute("data-series")!)).toEqual([[30, null, null]]);
    expect(screen.getByText("Users")).toBeInTheDocument();
    expect(container.querySelector("[data-agent-usage-k-note]")?.textContent).toMatch(
      /^Only finished days on which at least 5 people used the agent count\..*Days without figures in this period: 2\.$/,
    );
  });

  it("shows everyone's events as counts per kind, the days under k as gaps", async () => {
    api.eventCounts.mockResolvedValue({
      min_group_size: 5,
      kinds: ["tool.executed"],
      by_day: [
        { day: "2026-12-19", state: "shown", events: { "tool.executed": 12 } },
        { day: "2026-12-20", state: "shown", events: {} },
        { day: "2026-12-21", state: "open", events: null },
      ],
      totals: { "tool.executed": 12 },
      days_left_out: { under_k: 0, not_counted: 0, open: 1, gone: 0 },
    });
    api.usage.mockResolvedValue(usage({ by_day: [] }));
    const { container } = show();

    const chart = await screen.findByRole("img", { name: /Events per day and kind/ });
    expect(JSON.parse(chart.getAttribute("data-series")!)).toEqual([[12, null, null]]);
    expect(container.querySelector("[data-agent-event-counts-note]")?.textContent).toMatch(
      /at least 5 people sent that kind.*Days without figures in this period: 1\.$/,
    );
  });

  it("shows the SHA-256 of a call's arguments, shortened, with the whole value in its label", async () => {
    const sha = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08";
    api.events.mockResolvedValue([
      event({ id: "e-1", data: { tool: "read_range", outcome: "ok", arguments_sha256: sha } }),
      event({ id: "e-2", type: "approval.decided", data: { tool: "write_range", decision: "approved", arguments_sha256: sha } }),
      event({ id: "e-3", data: { tool: "no_hash", outcome: "ok" } }),
    ]);
    show();

    await screen.findByText("no_hash");
    expect(screen.getAllByText(`${sha.slice(0, 12)}…`)).toHaveLength(2);
    expect(screen.getAllByLabelText(`Arguments SHA-256: ${sha}`)).toHaveLength(2);
  });

  it("shows what a signed-in device reported, on request", async () => {
    const sha = "ab".repeat(32);
    const base = { agent_id: "a-1", user_id: "u-me", created_at: "2026-10-01T09:00:00Z", last_used_at: null, expires_at: "2027-01-01T00:00:00Z", idle_expires_at: "2026-12-01T00:00:00Z" };
    api.signIns.mockResolvedValue([
      {
        ...base,
        device_id: "d1",
        device_label: "Ada's laptop",
        device: { os: "Windows 11", app_version: "0.7.1", plugins: [{ name: "excel-tools", sha256: sha }], mcp_programs: [], reported_at: "2026-10-02T09:00:00Z" },
      },
      { ...base, device_id: "d2", device_label: "Office PC", device: null },
    ]);
    show();

    await screen.findByText("Ada's laptop");
    const [first, second] = screen.getAllByRole("button", { name: "Show device report" });
    await userEvent.click(first);
    expect(await screen.findByText("excel-tools")).toBeInTheDocument();
    expect(screen.getByText(`${sha.slice(0, 12)}…`)).toBeInTheDocument();
    await userEvent.click(second);
    expect(await screen.findByText("Not reported yet")).toBeInTheDocument();
  });

  it("shows another person's device with no time or day, its report without when it came", async () => {
    api.signIns.mockResolvedValue([
      {
        device_id: "d3",
        agent_id: "a-1",
        user_id: null,
        device_label: null,
        created_at: null,
        last_used_at: null,
        expires_at: null,
        idle_expires_at: null,
        device: { os: "Windows 11", app_version: "0.7.1", plugins: [], mcp_programs: [], reported_at: null },
      },
    ]);
    show();

    await userEvent.click(await screen.findByRole("button", { name: "Show device report" }));
    expect(await screen.findByText(/Windows 11/)).toBeInTheDocument();
    expect(screen.getAllByText("—")).toHaveLength(3);
    expect(screen.queryByText("Never")).not.toBeInTheDocument();
    expect(screen.queryByText(/^Reported/)).not.toBeInTheDocument();
  });

  it("names the viewer's own events and nobody else's, and searches either", async () => {
    api.events.mockResolvedValue([
      event({ id: "e-mine", user_id: "u-me" }),
      event({ id: "e-other", user_id: null, data: { tool: "write_range", outcome: "ok" } }),
    ]);
    show();

    expect(await screen.findByText("me@plant.example")).toBeInTheDocument();
    expect(screen.getByText("Not shown")).toBeInTheDocument();
    expect(api.namePrincipals).toHaveBeenCalledWith([{ type: "user", id: "u-me" }]);

    // A row without a name must not break the search.
    await userEvent.type(screen.getAllByPlaceholderText(/Search/)[0], "write_range");
    await waitFor(() => expect(screen.queryByText("me@plant.example")).toBeNull());
    expect(screen.getByText("Not shown")).toBeInTheDocument();
  });
});

/** Let the timers run on, and the requests they start settle. */
async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

describe("an agent's activity, refreshing on its own", () => {
  beforeEach(() => vi.useFakeTimers({ shouldAdvanceTime: true }));
  afterEach(() => vi.useRealTimers());

  it("reads events and sign-ins again every thirty seconds, but not the usage or the counts", async () => {
    show();
    await waitFor(() => expect(api.signIns).toHaveBeenCalled());
    await waitFor(() => expect(api.usage).toHaveBeenCalled());
    await waitFor(() => expect(api.eventCounts).toHaveBeenCalled());
    await advance(0);
    const events = api.events.mock.calls.length;
    const signIns = api.signIns.mock.calls.length;
    const used = api.usage.mock.calls.length;
    const counted = api.eventCounts.mock.calls.length;

    api.events.mockResolvedValue([event({ data: { tool: "late_tool", outcome: "ok" } })]);
    await advance(30_100);
    expect(api.events.mock.calls.length).toBeGreaterThan(events);
    expect(api.signIns.mock.calls.length).toBeGreaterThan(signIns);
    expect(api.usage.mock.calls.length).toBe(used);
    expect(api.eventCounts.mock.calls.length).toBe(counted);
    expect(await screen.findByText("late_tool")).toBeInTheDocument();
  });
});
