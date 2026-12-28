/**
 * The commands the server certificate page shows next to its steps. Commands, not text: they stay the same in
 * every language. ``ca.crt`` is the file name the download gives (/api/install/ca.crt).
 */
export const CERT_COMMANDS = {
  /** Run on the server, in the install's tls folder: the fingerprint read where no network is in between. */
  fingerprintOnServer: "openssl x509 -noout -fingerprint -sha256 -in ca.crt",
  windows: "certutil -addstore -f Root ca.crt",
  macos: "sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain ca.crt",
  debian:
    "sudo cp ca.crt /usr/local/share/ca-certificates/fadenstack-ca.crt && sudo update-ca-certificates",
  fedora:
    "sudo cp ca.crt /etc/pki/ca-trust/source/anchors/fadenstack-ca.crt && sudo update-ca-trust",
} as const;

/** The certificate authority's file, as the server publishes it. Public: it holds no key. */
export const CA_DOWNLOAD_URL = "/api/install/ca.crt";

/** Each certificate in a PEM bundle as DER bytes. */
export function pemCertificates(pem: string): Uint8Array<ArrayBuffer>[] {
  const blocks = pem.match(/-----BEGIN CERTIFICATE-----([\s\S]*?)-----END CERTIFICATE-----/g) ?? [];
  return blocks.map((block) => {
    const base64 = block.replace(/-----(BEGIN|END) CERTIFICATE-----/g, "").replace(/\s+/g, "");
    return Uint8Array.from(atob(base64), (ch) => ch.charCodeAt(0));
  });
}

/** A certificate's SHA-256 fingerprint as devices and openssl show it: AB:CD:... */
export async function fingerprintSha256(der: Uint8Array<ArrayBuffer>): Promise<string> {
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", der));
  return Array.from(digest, (b) => b.toString(16).padStart(2, "0").toUpperCase()).join(":");
}
