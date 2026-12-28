/** The governance API's tool classes: core's defaults are seeded by a POST, never by reading the list. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { governanceApi } from "./governance";

const fetchMock = vi.fn();

function answer(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("governance API, tool classes", () => {
  it("seeds core's defaults with a POST, then reads the list with a GET", async () => {
    fetchMock.mockImplementation(async (url: string, init?: RequestInit) =>
      String(url).endsWith("/tool-classes/defaults")
        ? answer(200, { seeded: true })
        : answer(200, { data: [{ id: "c-1", tool_pattern: "find_tool", tool_class: "read" }] }),
    );
    const listed = await governanceApi.toolClasses.list();
    expect(listed.map((r) => r.tool_pattern)).toEqual(["find_tool"]);
    const calls = fetchMock.mock.calls.map(([url, init]) => [String(url), (init as RequestInit | undefined)?.method ?? "GET"]);
    expect(calls).toEqual([
      ["/api/admin/governance/tool-classes/defaults", "POST"],
      ["/api/admin/governance/tool-classes", "GET"],
    ]);
  });

  it("still lists the classes when the seed is refused (read-only access)", async () => {
    fetchMock.mockImplementation(async (url: string) =>
      String(url).endsWith("/tool-classes/defaults")
        ? answer(403, { detail: "Permission denied: governance.tools:write" })
        : answer(200, { data: [] }),
    );
    await expect(governanceApi.toolClasses.list()).resolves.toEqual([]);
  });
});
