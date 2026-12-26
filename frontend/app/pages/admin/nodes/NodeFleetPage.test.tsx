/**
 * The dashboard's "Onboard a node" opens the add-machine drawer.
 *
 * Found in an end-to-end run: it linked to /admin/nodes/onboarding, a page that
 * does not exist, which fell through to the machine detail route and showed
 * "API 400: Invalid node id."
 */
import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { nodesApi, type ManagedNode, type NodeJoinRequest } from "~/api/nodes";
import NodeFleetRow from "~/components/dashboard/NodeFleetRow";

import NodeFleetPage from "./NodeFleetPage";
import NodeOnboardingDrawer from "./NodeOnboardingPage";

beforeEach(() => {
  vi.spyOn(nodesApi, "list").mockResolvedValue([]);
  vi.spyOn(nodesApi, "listJoinRequests").mockResolvedValue([]);
  vi.spyOn(nodesApi, "installAddress").mockResolvedValue(null as never);
});
afterEach(() => vi.restoreAllMocks());

describe("adding a machine from the dashboard", () => {
  it("links to the machines page with the drawer asked for", () => {
    render(
      <MemoryRouter>
        <NodeFleetRow nodes={[]} onRefreshNode={() => undefined} refreshNode={vi.fn()} />
      </MemoryRouter>,
    );
    expect(screen.getByRole("link", { name: "Onboard a node" })).toHaveAttribute("href", "/admin/nodes?add=1");
  });

  it("opens the drawer when the machines page is asked for it", async () => {
    render(
      <MemoryRouter initialEntries={["/admin/nodes?add=1"]}>
        <NodeFleetPage />
      </MemoryRouter>,
    );
    expect(await screen.findByText("Add a machine", { selector: "h6" })).toBeInTheDocument();
  });

  it("stays closed otherwise", async () => {
    render(
      <MemoryRouter initialEntries={["/admin/nodes"]}>
        <NodeFleetPage />
      </MemoryRouter>,
    );
    await screen.findByText("Machines");
    expect(screen.queryByText("Waiting for approval")).not.toBeInTheDocument();
  });
});

const request: NodeJoinRequest = {
  id: "req-1",
  code: "K7Q2",
  agent_id: "agent-new",
  host: "spark-b",
  source_ip: "10.0.0.9",
  version: "0.7.5",
  capabilities: {},
  created_at: "2026-12-26T12:00:00Z",
  expires_at: "2026-12-26T12:30:00Z",
};

const machine = {
  id: "node-new",
  agent_id: "agent-new",
  host: "spark-b",
  status: "healthy",
  labels: {},
  capabilities: {},
  maintenance_mode: false,
  draining: false,
  scheduler_eligible: true,
  created_at: "2026-12-26T12:00:02Z",
  updated_at: "2026-12-26T12:00:02Z",
} as ManagedNode;

/** Let the timers run on, and the requests they start settle. */
async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

describe("screens that change without a click", () => {
  beforeEach(() => vi.useFakeTimers({ shouldAdvanceTime: true }));
  afterEach(() => vi.useRealTimers());

  it("asks for new join requests while the drawer is open, and stops once it is closed", async () => {
    const listJoinRequests = vi.mocked(nodesApi.listJoinRequests);
    const { rerender } = render(<NodeOnboardingDrawer open onClose={() => undefined} />);
    await advance(0);
    const opened = listJoinRequests.mock.calls.length;

    // A machine asks to join while the operator watches: it shows without a reload.
    listJoinRequests.mockResolvedValue([request]);
    await advance(3_100);
    expect(listJoinRequests.mock.calls.length).toBeGreaterThan(opened);
    expect(await screen.findByText("K7Q2")).toBeInTheDocument();

    rerender(<NodeOnboardingDrawer open={false} onClose={() => undefined} />);
    await advance(0);
    const closed = listJoinRequests.mock.calls.length;
    await advance(30_000);
    expect(listJoinRequests.mock.calls.length).toBe(closed);
  });

  it("refreshes the machines list on its own", async () => {
    const list = vi.mocked(nodesApi.list);
    render(
      <MemoryRouter initialEntries={["/admin/nodes"]}>
        <NodeFleetPage />
      </MemoryRouter>,
    );
    await screen.findByText("Machines");
    const first = list.mock.calls.length;

    list.mockResolvedValue([machine]);
    await advance(10_100);
    expect(list.mock.calls.length).toBeGreaterThan(first);
    expect(await screen.findByText("spark-b")).toBeInTheDocument();
  });

  it("shows an approved machine without a reload, though its row comes after the approval", async () => {
    const list = vi.mocked(nodesApi.list);
    vi.mocked(nodesApi.listJoinRequests).mockResolvedValue([request]);
    vi.spyOn(nodesApi, "approveJoinRequest").mockResolvedValue(undefined as never);
    render(
      <MemoryRouter initialEntries={["/admin/nodes?add=1"]}>
        <NodeFleetPage />
      </MemoryRouter>,
    );
    fireEvent.click(await screen.findByRole("button", { name: "Approve" }));
    await advance(0);
    const approved = list.mock.calls.length;

    // The row is not there yet: the list looks again every second, not every ten.
    await advance(1_100);
    expect(list.mock.calls.length).toBeGreaterThan(approved);

    // About 2 s later the machine has made its row.
    list.mockResolvedValue([machine]);
    await advance(1_100);
    expect(await screen.findAllByText("spark-b")).not.toHaveLength(0);

    // Here: back to the normal pace.
    const arrived = list.mock.calls.length;
    await advance(5_000);
    expect(list.mock.calls.length).toBe(arrived);
  });

  it("stops looking fast after a minute when the machine never comes", async () => {
    const list = vi.mocked(nodesApi.list);
    vi.mocked(nodesApi.listJoinRequests).mockResolvedValue([request]);
    vi.spyOn(nodesApi, "approveJoinRequest").mockResolvedValue(undefined as never);
    render(
      <MemoryRouter initialEntries={["/admin/nodes?add=1"]}>
        <NodeFleetPage />
      </MemoryRouter>,
    );
    fireEvent.click(await screen.findByRole("button", { name: "Approve" }));
    await advance(0);
    const approved = list.mock.calls.length;
    // A minute passes, a second at a time: it looks every second all along.
    for (let second = 0; second < 61; second++) await advance(1_000);
    expect(list.mock.calls.length - approved).toBeGreaterThanOrEqual(55);

    // Then back to the normal pace.
    const after = list.mock.calls.length;
    await advance(5_000);
    expect(list.mock.calls.length).toBe(after);
  });
});
