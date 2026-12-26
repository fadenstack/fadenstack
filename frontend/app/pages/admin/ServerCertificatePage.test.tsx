/**
 * Admin → Server certificate: the authority's file and fingerprint when devices need it, nothing otherwise.
 */
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { nodesApi } from "~/api/nodes";
import { renderPage } from "~/test/renderPage";

import ServerCertificatePage from "./ServerCertificatePage";

const SHA = "a".repeat(64);

function address(caSha256: string | null) {
  return {
    url: "https://10.0.0.5",
    seen_as: "https://10.0.0.5",
    candidates: [],
    request_origin_is_reachable: true,
    ca_sha256: caSha256,
  };
}

describe("ServerCertificatePage", () => {
  afterEach(() => vi.restoreAllMocks());

  it("offers the authority's file with its fingerprint and the steps per system", async () => {
    vi.spyOn(nodesApi, "installAddress").mockResolvedValue(address(SHA));
    renderPage(<ServerCertificatePage />);

    const download = await screen.findByRole("link", { name: /ca\.crt/ });
    expect(download).toHaveAttribute("href", "/api/install/ca.crt");
    expect(screen.getByText(SHA)).toBeInTheDocument();
    expect(screen.getByText("certutil -addstore -f Root ca.crt")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("tab", { name: "Linux" }));
    expect(screen.getByText(/update-ca-certificates/)).toBeInTheDocument();
  });

  it("says there is nothing to install when devices trust the certificate already", async () => {
    vi.spyOn(nodesApi, "installAddress").mockResolvedValue(address(null));
    renderPage(<ServerCertificatePage />);

    expect(await screen.findByText(/There is nothing to install/)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /ca\.crt/ })).not.toBeInTheDocument();
  });
});
