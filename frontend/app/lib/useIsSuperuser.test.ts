/**
 * What only a superuser may set stays locked until the server says the person is one.
 */
import { renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { auth, type AuthUser } from "~/api/auth";

import { useIsSuperuser } from "./useIsSuperuser";

afterEach(() => vi.restoreAllMocks());

const person = (is_superuser: boolean) => ({ is_superuser }) as AuthUser;

describe("useIsSuperuser", () => {
  it("is false until the answer is in, then follows it", async () => {
    vi.spyOn(auth, "me").mockResolvedValue(person(true));
    const { result } = renderHook(() => useIsSuperuser());
    expect(result.current).toBe(false);
    await waitFor(() => expect(result.current).toBe(true));
  });

  it("stays false for anyone else, and when the question fails", async () => {
    const ask = vi.spyOn(auth, "me").mockResolvedValueOnce(person(false));
    const first = renderHook(() => useIsSuperuser());
    await waitFor(() => expect(ask).toHaveBeenCalledTimes(1));
    expect(first.result.current).toBe(false);

    ask.mockRejectedValueOnce(new Error("offline"));
    const second = renderHook(() => useIsSuperuser());
    await waitFor(() => expect(ask).toHaveBeenCalledTimes(2));
    expect(second.result.current).toBe(false);
  });
});
