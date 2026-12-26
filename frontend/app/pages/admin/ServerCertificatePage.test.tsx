/**
 * Admin → Server certificate: the authority's file and fingerprints when devices need it, nothing otherwise.
 */
import { createHash } from "node:crypto";

import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { nodesApi } from "~/api/nodes";
import { renderPage } from "~/test/renderPage";

import ServerCertificatePage from "./ServerCertificatePage";
import { fingerprintSha256, pemCertificates } from "./serverCertificateCommands";

const SHA = "a".repeat(64);
// Two blocks of stand-in bytes, not real certificates: the page only decodes and hashes each block.
const FIRST = Buffer.from("first certificate bytes");
const SECOND = Buffer.from("second certificate bytes");
const PEM = [FIRST, SECOND]
  .map((der) => `-----BEGIN CERTIFICATE-----\n${der.toString("base64")}\n-----END CERTIFICATE-----\n`)
  .join("");

function colonHex(der: Buffer): string {
  return createHash("sha256").update(der).digest("hex").toUpperCase().match(/../g)!.join(":");
}

function address(caSha256: string | null) {
  return {
    url: "https://10.0.0.5",
    seen_as: "https://10.0.0.5",
    candidates: [],
    request_origin_is_reachable: true,
    ca_sha256: caSha256,
  };
}

describe("serverCertificateCommands", () => {
  it("gives each certificate's SHA-256 fingerprint as devices show it", async () => {
    const ders = pemCertificates(PEM);
    expect(ders).toHaveLength(2);
    expect(await fingerprintSha256(ders[0])).toBe(colonHex(FIRST));
    expect(await fingerprintSha256(ders[1])).toBe(colonHex(SECOND));
  });
});

describe("ServerCertificatePage", () => {
  afterEach(() => vi.restoreAllMocks());

  it("offers the file, each certificate's fingerprint, the check on the server and the steps", async () => {
    vi.spyOn(nodesApi, "installAddress").mockResolvedValue(address(SHA));
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(PEM, { status: 200 }));
    renderPage(<ServerCertificatePage />);

    const download = await screen.findByRole("link", { name: /ca\.crt/ });
    expect(download).toHaveAttribute("href", "/api/install/ca.crt");
    expect(await screen.findByText(colonHex(FIRST))).toBeInTheDocument();
    expect(screen.getByText(colonHex(SECOND))).toBeInTheDocument();
    expect(screen.getByText("openssl x509 -noout -fingerprint -sha256 -in ca.crt")).toBeInTheDocument();
    expect(screen.getByText(/never a key/)).toBeInTheDocument();
    expect(screen.getByText("certutil -addstore -f Root ca.crt")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("tab", { name: "Linux" }));
    expect(screen.getByText(/update-ca-certificates/)).toBeInTheDocument();
  });

  it("says there is nothing to install when devices trust the certificate already", async () => {
    vi.spyOn(nodesApi, "installAddress").mockResolvedValue(address(null));
    const fetched = vi.spyOn(globalThis, "fetch");
    renderPage(<ServerCertificatePage />);

    expect(await screen.findByText(/There is nothing to install/)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /ca\.crt/ })).not.toBeInTheDocument();
    expect(fetched).not.toHaveBeenCalled();
  });
});
