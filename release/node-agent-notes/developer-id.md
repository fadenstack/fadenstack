Standalone agent binaries for Linux and for Macs with Apple silicon, no Python needed.

`faden-agent-linux-x86_64`, `faden-agent-linux-aarch64`, `faden-agent-macos-arm64` and `faden-agent-macos-arm64.pkg`,
each with a `.sha256` file. There is no build for Intel Macs.

Fadenstack-authored agent code is licensed under Apache-2.0.
Bundled dependencies retain their own licenses: each binary's
`.THIRD-PARTY-NOTICES.txt` carries their texts, and
`faden-agent license --third-party` prints the same.

Machines normally get them through the install line on the Fadenstack **Machines → Add a machine** page.
Fadenstack 0.7.4 is the first server release whose install line gets this version. The install line checks the
download against the SHA-256 that the server pins, whether the file comes from GitHub or from the server.

The Linux binaries are built in Debian bookworm (glibc 2.36), so they run on that and newer.

[[mac-line]]
It needs Fadenstack 0.7.4 or newer and runs on macOS 27 and newer. To check the signatures on a Mac:

```
codesign -dv --verbose=2 faden-agent-macos-arm64
pkgutil --check-signature faden-agent-macos-arm64.pkg
spctl --assess --type install -vv faden-agent-macos-arm64.pkg
```
