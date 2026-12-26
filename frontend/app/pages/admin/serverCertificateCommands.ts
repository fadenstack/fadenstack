/**
 * The commands the server certificate page shows next to its steps. Commands, not text: they stay the same in
 * every language. ``ca.crt`` is the file name the download gives (/api/install/ca.crt).
 */
export const CERT_COMMANDS = {
  hashWindows: "certutil -hashfile ca.crt SHA256",
  hashUnix: "shasum -a 256 ca.crt",
  windows: "certutil -addstore -f Root ca.crt",
  macos: "sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain ca.crt",
  debian:
    "sudo cp ca.crt /usr/local/share/ca-certificates/fadenstack-ca.crt && sudo update-ca-certificates",
  fedora:
    "sudo cp ca.crt /etc/pki/ca-trust/source/anchors/fadenstack-ca.crt && sudo update-ca-trust",
} as const;

/** The certificate authority's file, as the server publishes it. Public: it holds no key. */
export const CA_DOWNLOAD_URL = "/api/install/ca.crt";
