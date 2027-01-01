# Security policy

## Reporting a vulnerability

Please tell us privately first. Do not report a security problem in a public issue, pull request or discussion.

Report it in one of these ways:

- **By e-mail:** <security@fadenstack.com>.
- **On GitHub:** this repository's **Security** tab, **Report a vulnerability**. Only the maintainers see the
  report.
- **Through our contact form:** <https://emagin8.de/contact?subject=Fadenstack%20security>, with the subject
  "Fadenstack security".

Describe what you found and how to reproduce it:

- the release (`faden version` prints it) and the part concerned: the server, the `faden` command, the machine
  agent (`faden-agent`), a container image, an agent or an SDK;
- the steps, the requests or a small proof of concept;
- what an attacker gains, and what they need first (an account, a role, access to the network).

English and German are both fine.

## What happens next

We confirm that we received your report and keep you informed while we fix it. A fix ships in a release; we then
publish a security advisory on GitHub that describes the problem and names you, if you want to be named. Please
keep the details to yourself until that release is out.

We keep your name and contact details only while the case is open. When it closes (the fix is out and the
advisory published), we delete them; the technical record of the problem and its fix stays, without them.

When a vulnerability in a Fadenstack product is actively exploited, or an incident affects its security, we tell
its users without undue delay, in a security advisory on GitHub and on <https://fadenstack.com/security/>, with
what to do.

## Please don't

- test against installations you do not own or are not allowed to test;
- access, change or delete data that isn't yours;
- disrupt a service (no denial-of-service testing).

## Supported versions

Security fixes go into the latest release. Keep your installation current with `faden upgrade`.

| Version | Security fixes |
| --- | --- |
| Fadenstack 0.7.3 (latest) | Yes |
| Fadenstack 0.7.2 and older | No: upgrade to 0.7.3 first |
| The Fadenstack SDKs for .NET, TypeScript and Python: the latest release of each | Yes |
| Older versions of the SDKs | No: update first |
| The Fadenstack agents: the Chrome extension, the Office add-ins, the desktop agent and the Nextcloud app | The latest release of each, until at least 8 December 2027, which we may extend; report a problem in them as above |

## Checking a release

From 0.7.1, every file of a release (the `faden` command for Linux, macOS and Windows, the wheel and the source
archive) and every image the release builds for the server's services (base, backend, frontend, gateway, MCP, PII
and skills) comes with:

- an SBOM in CycloneDX 1.6, with data fields of BSI TR-03183-2 (`<file>.cdx.json` on the GitHub release; for an
  image, `<image>-<digest>.cdx.json`);
- the vulnerability scan's result as OpenVEX (`.openvex.json`), and a CSAF document for each finding that affects us;
- a signature and SLSA provenance, made by our release workflow with Sigstore (the bundle `<file>.sigstore.json`) and
  as a GitHub attestation.

In an image's SBOM name, `<digest>` stands for the first 12 hex digits of the image's digest.

The SBOMs of the images list the packages inside them. They leave out native libraries that some Python packages bundle,
for example Pillow and cryptography. The images' scan result does not cover these libraries. The SBOMs of the `faden`
programs, the wheel and the source archive are incomplete: they leave out the Python packages the command needs. For the
programs, they also leave out the bundled Python and its native libraries. The scan result of these files does not cover
the missing parts. Beside each program, `<name>.THIRD-PARTY-NOTICES.txt` lists what it bundles.

The image of the provenance module (`ghcr.io/fadenstack/provenance`) is built by the module's own repository, for
linux/amd64 and linux/arm64. From 0.7.5, it is signed with our own cosign key (ECDSA P-256), not with Sigstore's
keyless signing. The same key signs a SLSA provenance attestation: the record that the image's build workflow writes,
checked and then signed. These signatures are not recorded in Sigstore's public transparency log, so cosign is told not to look
for one. The signature covers the image index, which the tag names. A single platform's digest has no signature of its
own, so check the tag or the index digest. The image also carries the SBOM and build provenance that Docker BuildKit
attaches, unsigned. It has no CycloneDX file, OpenVEX or keyless Sigstore signature. The public key is at
<https://fadenstack.com/security/provenance-cosign.pub> and in this repository as `keys/provenance-cosign.pub`. The
file's SHA-256 is `5eb3c0a77067123b0cc80cac90a7980fe6a88308cb2b70bc6351790577bd2a2b`. `<tag>` is the version without
the v, for example 0.7.5:

```bash
cosign verify --key provenance-cosign.pub --insecure-ignore-tlog=true ghcr.io/fadenstack/provenance:<tag>
cosign verify-attestation --key provenance-cosign.pub --type slsaprovenance1 --insecure-ignore-tlog=true ghcr.io/fadenstack/provenance:<tag>
```

We checked these commands with cosign 3.1.4.

Two more parts are built by their own workflows and are not covered:

- the machine agent (`faden-agent`), released here as `node-agent-v<version>`: each file comes with a SHA-256
  checksum and an SPDX SBOM, both unsigned. The SBOM names only the file itself;
  `<file>.THIRD-PARTY-NOTICES.txt` lists what it bundles;
- the runtime images (`ghcr.io/fadenstack/ray-runtime-*`): no SBOM file, OpenVEX, Sigstore signature or GitHub
  attestation.

To check a file you downloaded, with [cosign](https://docs.sigstore.dev/cosign/) or the GitHub CLI:

```bash
cosign verify-blob --bundle <file>.sigstore.json \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp '^https://github\.com/fadenstack/fadenstack/\.github/workflows/release-supply-chain\.yml@' \
  <file>
gh attestation verify <file> --repo fadenstack/fadenstack
```

And an image:

```bash
gh attestation verify oci://ghcr.io/fadenstack/gateway:<version> --repo fadenstack/fadenstack
```

The SDKs are signed by the same workflow: check them with
`--repo fadenstack/<repository> --signer-repo fadenstack/fadenstack`. So is the Nextcloud app, from its first
release. The Chrome extension, the Office add-ins and the desktop agent are built in private repositories, which
cannot carry GitHub attestations: the same workflow signs their files with our own cosign key instead. Releases from
before 6 December 2026, when the key was made, are not signed. These signatures are not recorded in Sigstore's public
transparency log, so cosign is told not to look for one. The public key is
[`keys/agents-cosign.pub`](keys/agents-cosign.pub) (ECDSA P-256; the file's SHA-256 is
`d8be1d41665115ff7ea5b9b0ec0aafb21265621590676a8eb1712fcd8fd26d8c`); our security page publishes the same key at
<https://fadenstack.com/security/#signing-key>:

```bash
cosign verify-blob --key agents-cosign.pub --bundle <file>.sigstore.json --insecure-ignore-tlog=true <file>
```

## Scope

This policy covers this repository and what is released from it: the server's services, the `faden` command,
the machine agent, the runtime helper and the container images published under `ghcr.io/fadenstack`. Report a
problem in the Fadenstack agents or SDKs the same way.

Our policy page on the website says the same: <https://fadenstack.com/security/#report>. The machine-readable
contact is <https://fadenstack.com/.well-known/security.txt>.
